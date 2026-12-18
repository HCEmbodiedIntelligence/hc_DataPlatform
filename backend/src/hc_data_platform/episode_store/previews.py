"""Processing-owned browser derivatives; authorization never starts an encoder.

Primary package files remain immutable. Preview READY follows verified object
publication, and every grant requires a fresh scoped committed-package lookup.
"""

import errno
import hmac
import io
import json
import os
import shutil
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager, suppress
from contextvars import copy_context
from datetime import datetime, timedelta, timezone
from fractions import Fraction
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Literal
from uuid import uuid4

import av
import numpy as np
from PIL import Image
from pydantic import Field

from hc_data_platform.core.context import current_request_context
from hc_data_platform.core.errors import problem
from hc_data_platform.data_formats.depth_evidence import file_hash
from hc_data_platform.data_formats.holobrain_depth import DepthProfile, parallel_decode
from hc_data_platform.data_formats.lerobot_layout import VIDEO_PATH
from hc_data_platform.data_formats.video import preview_timescale
from hc_data_platform.storage.local_cache import (
    CacheError,
    cleanup_cache_for,
    local_payload_cache_for,
)

from .errors import PackageConflict
from .media.realsense_colorizer import RealSenseColorizer, display_profile
from .models import DataVersionRef, Digest, FileEntry, FrozenModel, canonical, digest
from .scope import assert_scope
from .validation import parquet_rows

PROFILE = "rs-2.58.4-dynamic-jet-h264-v1"


class PreviewReceipt(FrozenModel):
    data: DataVersionRef
    feature: str
    profile_id: Literal[PROFILE] = PROFILE
    source_hash: Digest
    source_video_sha256: Digest
    object_key: str
    file: FileEntry
    kind: Literal["rgb-video", "depth-preview"]
    source_reused: bool
    fps: float = Field(gt=0, allow_inf_nan=False)
    width: int = Field(gt=0)
    height: int = Field(gt=0)
    depth_min_m: float | None = None
    depth_max_m: float | None = None
    colorizer: dict | None = None


class EpisodePreviewGrant(FrozenModel):
    data: DataVersionRef
    feature: str
    profile_id: str
    kind: Literal["rgb-video", "depth-preview"]
    source_reused: bool
    source_video_sha256: Digest
    media_sha256: Digest
    frame_count: int = Field(gt=0)
    fps: float = Field(gt=0)
    width: int = Field(gt=0)
    height: int = Field(gt=0)
    depth_min_m: float | None = None
    depth_max_m: float | None = None
    colorizer: dict | None = None
    media_url: str
    expires_at: datetime


class EpisodePreviews:
    def __init__(self, files, committer, directory, *, signer=None, checkpoint=lambda stage: None):
        self.files, self.committer, self.directory = files, committer, directory
        self.repository, self.storage = files.repository, files.storage
        self.signer, self.checkpoint = signer, checkpoint

    @staticmethod
    def _key(data, feature):
        return (*data.identity.scope, data.data_version_id, feature, PROFILE)

    @staticmethod
    def _source(package, feature):
        info = package.document("meta/info.json")
        camera = info["features"].get(feature)
        if camera is None or camera["dtype"] != "video":
            raise KeyError("selected feature is not a package camera")
        relative = VIDEO_PATH.format(video_key=feature, chunk_index=0, file_index=0)
        entry = package.entries[relative]
        source_hash = digest(
            {
                "data": package.receipt.data.model_dump(mode="json"),
                "feature": feature,
                "profile": PROFILE,
                "video": entry.model_dump(mode="json"),
            }
        )
        return info, camera, entry, source_hash

    @staticmethod
    def _prefix(data, feature):
        return (
            f"episode-previews/{digest(data.identity.key)}/{data.data_version_id}"
            f"/{PROFILE}/{digest(feature)}"
        )

    @contextmanager
    def _rebuild_lock(self, key: str):
        cache = cleanup_cache_for(self.storage)
        if cache is not None:
            with cache.rebuild_lock(key):
                yield
            return
        connections = getattr(self.repository, "connections", None)
        if callable(connections):
            connection = connections()
            try:
                connection.execute(
                    "SELECT pg_advisory_lock(hashtextextended(%s, 0))",
                    ("episode-preview/rebuild/1:" + key,),
                )
                connection.commit()
                yield
            finally:
                connection.close()
            return
        yield

    @staticmethod
    def _same_preview_contract(left: PreviewReceipt, right: PreviewReceipt) -> bool:
        return (
            left.data == right.data
            and left.feature == right.feature
            and left.profile_id == right.profile_id
            and left.source_hash == right.source_hash
            and left.source_video_sha256 == right.source_video_sha256
            and left.kind == right.kind
            and left.source_reused == right.source_reused
            and left.fps == right.fps
            and left.width == right.width
            and left.height == right.height
            and left.depth_min_m == right.depth_min_m
            and left.depth_max_m == right.depth_max_m
            and left.colorizer == right.colorizer
        )

    def _row(self, data, feature):
        assert_scope(data.identity)
        with self.repository.transaction() as cursor:
            cursor.execute(
                """SELECT status,source_hash,receipt FROM episode_store.media_previews
                WHERE organization_id=%s AND project_id=%s AND region_code=%s
                  AND data_version_id=%s AND feature=%s AND profile_id=%s""",
                self._key(data, feature),
            )
            return cursor.fetchone()

    def _verified(self, package, feature, row, source_hash, *, verify_bytes=True, source_details=None):
        receipt = PreviewReceipt.model_validate(row[2])
        expected_key = (
            f"{receipt.data.package_prefix}/{receipt.file.path}"
            if receipt.source_reused
            else f"{self._prefix(receipt.data, feature)}/{receipt.file.path}"
        )
        if (
            receipt.data != package.receipt.data
            or receipt.feature != feature
            or row[1] != source_hash
            or receipt.source_hash != source_hash
            or receipt.object_key != expected_key
        ):
            raise PackageConflict("preview differs from its committed Episode inputs")
        info, camera, source, _ = source_details or self._source(package, feature)
        is_depth = camera.get("info", {}).get("is_depth_map", False)
        if (
            receipt.kind != ("depth-preview" if is_depth else "rgb-video")
            or receipt.fps != info["fps"]
            or (
                is_depth
                and (
                    receipt.depth_min_m != camera["info"]["video.depth_min"]
                    or receipt.depth_max_m != camera["info"]["video.depth_max"]
                    or receipt.colorizer != display_profile(receipt.depth_max_m)
                )
            )
            or (not is_depth and receipt.colorizer is not None)
        ):
            raise PackageConflict("preview display profile differs from the camera declaration")
        if receipt.source_video_sha256 != source.sha256 or (
            receipt.source_reused and (receipt.file != source or receipt.kind != "rgb-video")
        ):
            raise PackageConflict("preview source file differs from the committed camera")
        head = self.storage.head(receipt.object_key)
        if head is None and not receipt.source_reused and self.committer is not None:
            with self._rebuild_lock(receipt.object_key):
                fresh = self._row(receipt.data, feature)
                if fresh and fresh[0] == "READY":
                    latest = PreviewReceipt.model_validate(fresh[2])
                    if self._same_preview_contract(latest, receipt):
                        receipt = latest
                head = self.storage.head(receipt.object_key)
                if head is None:
                    rebuilt = self._materialize(
                        package, feature, info, camera, source, source_hash
                    )
                    if rebuilt != receipt:
                        if not self._same_preview_contract(rebuilt, receipt):
                            raise PackageConflict(
                                "rebuilt preview differs from its committed receipt"
                            )
                        with self.repository.transaction() as cursor:
                            cursor.execute(
                                """UPDATE episode_store.media_previews
                                SET receipt=%s::jsonb,updated_at=clock_timestamp()
                                WHERE organization_id=%s AND project_id=%s AND region_code=%s
                                  AND data_version_id=%s AND feature=%s AND profile_id=%s
                                  AND status='READY' AND source_hash=%s""",
                                (
                                    canonical(rebuilt.model_dump(mode="json")).decode(),
                                    *self._key(receipt.data, feature),
                                    source_hash,
                                ),
                            )
                        receipt = rebuilt
                head = self.storage.head(receipt.object_key)
        if head is None or head.size != receipt.file.size:
            raise PackageConflict("ready preview file is missing or changed")
        if verify_bytes:
            with self.files.cache.file(self.storage, receipt.object_key, receipt.file):
                pass
        return receipt

    def prepare_all(self, data):
        package = self.files.open(data.identity, data.data_version_id)
        info = package.document("meta/info.json")
        video_keys = [key for key, item in info["features"].items() if item["dtype"] == "video"]
        if len(video_keys) <= 1:
            return tuple(self.prepare(data, key) for key in video_keys)
        with self.repository.writer_lock(data.identity):
            package = self.files.open(data.identity, data.data_version_id)
            if package.receipt.data != data:
                raise PackageConflict("preview input reference is not the committed version")
            results = {}
            pending = []
            for feature in video_keys:
                source_details = self._source(package, feature)
                feature_info, camera, entry, source_hash = source_details
                row = self._row(data, feature)
                if row and row[0] == "READY":
                    receipt = self._verified(
                        package, feature, row, source_hash, source_details=source_details
                    )
                    results[feature] = self._prime(package, receipt, feature_info)
                    continue
                with self.repository.transaction() as cursor:
                    cursor.execute(
                        """INSERT INTO episode_store.media_previews
                        (organization_id,project_id,region_code,dataset_id,episode_id,data_version_id,
                         feature,profile_id,source_hash,status)
                        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,'PREPARING')
                        ON CONFLICT
                            (organization_id,project_id,region_code,data_version_id,feature,profile_id)
                        DO UPDATE SET status='PREPARING',failure_code=NULL,updated_at=clock_timestamp()
                        WHERE media_previews.source_hash=EXCLUDED.source_hash
                          AND media_previews.status != 'READY'""",
                        (*data.identity.key, data.data_version_id, feature, PROFILE, source_hash),
                    )
                    if cursor.rowcount != 1:
                        raise PackageConflict("preview inputs changed for the same version/profile")
                pending.append((feature, feature_info, camera, entry, source_hash))
            if pending:
                materialized = {}
                first_exc = None
                with ThreadPoolExecutor(
                    max_workers=min(4, len(pending)), thread_name_prefix="ep-preview"
                ) as pool:
                    futures = [
                        (
                            feature,
                            source_hash,
                            feature_info,
                            pool.submit(
                                copy_context().run,
                                self._materialize,
                                package,
                                feature,
                                feature_info,
                                camera,
                                entry,
                                source_hash,
                            ),
                        )
                        for feature, feature_info, camera, entry, source_hash in pending
                    ]
                    for feature, source_hash, feature_info, future in futures:
                        try:
                            materialized[feature] = (source_hash, feature_info, future.result())
                        except BaseException as exc:
                            if first_exc is None:
                                first_exc = exc
                if first_exc is not None:
                    for feature, _feature_info, _camera, _entry, _source_hash in pending:
                        with suppress(Exception), self.repository.transaction() as cursor:
                            cursor.execute(
                                """UPDATE episode_store.media_previews
                                SET status='FAILED',failure_code=%s,updated_at=clock_timestamp()
                                WHERE organization_id=%s AND project_id=%s AND region_code=%s
                                  AND data_version_id=%s AND feature=%s AND profile_id=%s
                                  AND status='PREPARING'""",
                                (type(first_exc).__name__, *self._key(data, feature)),
                            )
                    raise first_exc
                for feature, _feature_info, _camera, _entry, _source_hash in pending:
                    source_hash, feature_info, receipt = materialized[feature]
                    self._prime(package, receipt, feature_info)
                    self.checkpoint("objects_verified")
                    with self.repository.transaction() as cursor:
                        cursor.execute(
                            """UPDATE episode_store.media_previews
                            SET status='READY',receipt=%s::jsonb,updated_at=clock_timestamp()
                            WHERE organization_id=%s AND project_id=%s AND region_code=%s
                              AND data_version_id=%s AND feature=%s AND profile_id=%s
                              AND status='PREPARING' AND source_hash=%s""",
                            (
                                canonical(receipt.model_dump(mode="json")).decode(),
                                *self._key(data, feature),
                                source_hash,
                            ),
                        )
                        if cursor.rowcount != 1:
                            raise PackageConflict("preview publication state changed")
                    self.checkpoint("database_committed")
                    results[feature] = receipt
            return tuple(results[key] for key in video_keys)

    def prepare(self, data: DataVersionRef, feature: str):
        """Called by processing, never by a GET/authorization request. Retry is idempotent."""
        with self.repository.writer_lock(data.identity):
            package = self.files.open(data.identity, data.data_version_id)
            if package.receipt.data != data:
                raise PackageConflict("preview input reference is not the committed version")
            source_details = self._source(package, feature)
            info, camera, entry, source_hash = source_details
            row = self._row(data, feature)
            if row and row[0] == "READY":
                receipt = self._verified(package, feature, row, source_hash, source_details=source_details)
                return self._prime(package, receipt, info)
            with self.repository.transaction() as cursor:
                cursor.execute(
                    """INSERT INTO episode_store.media_previews
                    (organization_id,project_id,region_code,dataset_id,episode_id,data_version_id,
                     feature,profile_id,source_hash,status)
                    VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,'PREPARING')
                    ON CONFLICT
                        (organization_id,project_id,region_code,data_version_id,feature,profile_id)
                    DO UPDATE SET status='PREPARING',failure_code=NULL,updated_at=clock_timestamp()
                    WHERE media_previews.source_hash=EXCLUDED.source_hash
                      AND media_previews.status != 'READY'""",
                    (*data.identity.key, data.data_version_id, feature, PROFILE, source_hash),
                )
                if cursor.rowcount != 1:
                    raise PackageConflict("preview inputs changed for the same version/profile")
            try:
                receipt = self._materialize(package, feature, info, camera, entry, source_hash)
                self._prime(package, receipt, info)
                self.checkpoint("objects_verified")
                with self.repository.transaction() as cursor:
                    cursor.execute(
                        """UPDATE episode_store.media_previews
                        SET status='READY',receipt=%s::jsonb,updated_at=clock_timestamp()
                        WHERE organization_id=%s AND project_id=%s AND region_code=%s
                          AND data_version_id=%s AND feature=%s AND profile_id=%s
                          AND status='PREPARING' AND source_hash=%s""",
                        (
                            canonical(receipt.model_dump(mode="json")).decode(),
                            *self._key(data, feature),
                            source_hash,
                        ),
                    )
                    if cursor.rowcount != 1:
                        raise PackageConflict("preview publication state changed")
                self.checkpoint("database_committed")
                return receipt
            except BaseException as exc:
                with suppress(Exception), self.repository.transaction() as cursor:
                    cursor.execute(
                        """UPDATE episode_store.media_previews
                        SET status='FAILED',failure_code=%s,updated_at=clock_timestamp()
                        WHERE organization_id=%s AND project_id=%s AND region_code=%s
                          AND data_version_id=%s AND feature=%s AND profile_id=%s
                          AND status='PREPARING'""",
                        (type(exc).__name__, *self._key(data, feature)),
                    )
                raise

    def _materialize(self, package, feature, info, camera, entry, source_hash):
        data = package.receipt.data
        is_depth = camera.get("info", {}).get("is_depth_map", False)
        depth_min, depth_max = None, None
        with ExitStack() as stack:
            reused = False
            local_source = None
            temporary = None
            if not is_depth:
                with package.file(entry.path) as cached_path:
                    with av.open(str(cached_path)) as probe:
                        probe_stream = probe.streams.video[0]
                        width, height = probe_stream.width, probe_stream.height
                        if width * height * 3 > 64 * 1024**2:
                            raise ValueError("preview input frame exceeds decode limit")
                        reused = (
                            probe_stream.codec_context.name == "h264"
                            and probe_stream.codec_context.format.name == "yuv420p"
                        )
                    if not reused:
                        self.directory.mkdir(parents=True, exist_ok=True)
                        temporary = stack.enter_context(
                            TemporaryDirectory(prefix="preview-", dir=self.directory)
                        )
                        local_source = Path(temporary) / "source.mp4"
                        try:
                            os.link(cached_path, local_source)
                        except OSError:
                            shutil.copyfile(cached_path, local_source)
            if reused:
                output_entry, key = entry, f"{data.package_prefix}/{entry.path}"
            else:
                masks, profile = None, None
                if is_depth:
                    self.directory.mkdir(parents=True, exist_ok=True)
                    temporary = stack.enter_context(
                        TemporaryDirectory(prefix="preview-", dir=self.directory)
                    )
                    local_source = Path(temporary) / "source.mp4"
                    with package.file(entry.path) as cached_path:
                        try:
                            os.link(cached_path, local_source)
                        except OSError:
                            shutil.copyfile(cached_path, local_source)
                    evidence = package.document("hc/modalities.json")["depth"][feature][
                        "evidence_path"
                    ]
                    declaration = package.document(f"{evidence}/profile.json")
                    profile = DepthProfile(
                        **{
                            key: declaration[key]
                            for key in ("depth_min", "depth_max", "shift", "use_log", "version")
                        }
                    )
                    if profile.sha256 != declaration["profile_sha256"]:
                        raise PackageConflict("preview depth profile checksum mismatch")
                    depth_min, depth_max = profile.depth_min, profile.depth_max
                    with package.file(f"{evidence}/validity/flags.parquet") as mask_path:
                        masks = iter(list(parquet_rows(mask_path)))
                source = stack.enter_context(av.open(str(local_source)))
                stream = source.streams.video[0]
                parallel_decode(stream)
                width, height = stream.width, stream.height
                if width * height * 3 > 64 * 1024**2:
                    raise ValueError("preview input frame exceeds decode limit")
                output = Path(temporary) / "media.mp4"
                width, height = width + width % 2, height + height % 2
                self._encode(
                    source,
                    stream,
                    output,
                    info.get("hc.media_frame_count", data.frame_count),
                    info["fps"],
                    width,
                    height,
                    masks=masks,
                    profile=profile,
                )
                sha = file_hash(output)
                # Content-addressed output also permits safe orphan recovery without overwrite.
                target = output.with_name(sha + ".mp4")
                output.rename(target)
                output_entry = FileEntry(
                    path=target.name, size=target.stat().st_size, sha256=sha, media_type="video/mp4"
                )
                prefix = self._prefix(data, feature)
                self.committer._put_file(Path(temporary), prefix, output_entry)
                key = f"{prefix}/{output_entry.path}"
        return PreviewReceipt(
            data=data,
            feature=feature,
            source_hash=source_hash,
            source_video_sha256=entry.sha256,
            object_key=key,
            file=output_entry,
            kind="depth-preview" if is_depth else "rgb-video",
            source_reused=reused,
            fps=info["fps"],
            width=width,
            height=height,
            depth_min_m=depth_min,
            depth_max_m=depth_max,
            colorizer=display_profile(depth_max) if is_depth else None,
        )

    @staticmethod
    def _encode(source, stream, output, frame_count, fps, width, height, *, masks, profile, checkpoint=lambda: None, verified_codes=None, offsets=None):
        """offsets[i] is the output time in ns of source frame i, or None to drop it."""
        rate, began, count = Fraction(str(fps)), time.monotonic(), 0
        clock = Fraction(1, 1_000_000_000)
        scale = preview_timescale(t for t in offsets if t is not None) if offsets is not None else None
        if offsets is not None and len(offsets) != frame_count:
            raise ValueError("preview frame selection does not cover the source")
        with (
            ExitStack() as resources,
            av.open(str(output), "w", options={"movflags": "+faststart"} if offsets is None else {
                "movflags": "+faststart",
                "movie_timescale": str(scale),
                "video_track_timescale": str(scale),
            }) as container,
        ):
            colorizer = (
                resources.enter_context(
                    RealSenseColorizer((stream.height, stream.width), depth_max=profile.depth_max)
                )
                if profile
                else None
            )
            encoder = container.add_stream("libx264", rate=rate)
            encoder.width, encoder.height, encoder.pix_fmt = width, height, "yuv420p"
            encoder.options = {"crf": "20", "preset": "veryfast", "threads": "2", "bf": "0", "g": "30"}
            if offsets is not None:
                encoder.time_base = Fraction(1, scale)
                encoder.codec_context.time_base = encoder.time_base
            frames = source.decode(stream) if verified_codes is None else verified_codes
            for frame in frames:
                checkpoint()
                if (
                    count >= frame_count
                    or time.monotonic() - began > 3600
                    or (verified_codes is None and (
                        frame.pts is None or abs(float(frame.pts * frame.time_base) - count / fps) > 1e-6
                    ))
                ):
                    raise ValueError("preview source frame count/time contract failed")
                if profile:
                    mask = next(masks, None)
                    if mask is None or mask["frame_index"] != count:
                        raise ValueError("preview depth mask/source frame mismatch")
                if offsets is not None and offsets[count] is None:
                    count += 1
                    continue
                if profile:
                    with Image.open(io.BytesIO(mask["flags_png"])) as image:
                        flags = np.asarray(image)
                    codes = frame.to_ndarray(format="gray12le") if verified_codes is None else frame
                    if flags.shape != codes.shape:
                        raise ValueError("preview depth mask shape mismatch")
                    pixels = colorizer.colorize_codes(codes, flags, profile)
                    frame = av.VideoFrame.from_ndarray(pixels, format="rgb24")
                if frame.width != width or frame.height != height:
                    # Pad odd sensor dimensions without changing the original package.
                    pixels = frame.to_ndarray(format="rgb24")
                    pixels = np.pad(
                        pixels, ((0, height - frame.height), (0, width - frame.width), (0, 0))
                    )
                    frame = av.VideoFrame.from_ndarray(pixels, format="rgb24")
                if offsets is None:
                    frame.pts, frame.time_base = count, 1 / rate
                else:
                    frame.pts, frame.time_base = offsets[count], clock
                for packet in encoder.encode(frame):
                    container.mux(packet)
                count += 1
            for packet in encoder.encode():
                container.mux(packet)
        if count != frame_count or (masks is not None and next(masks, None) is not None):
            raise ValueError("preview output frame count differs from Episode")
        with av.open(str(output)) as verified:
            video = verified.streams.video[0]
            if video.codec_context.name != "h264" or video.codec_context.format.name != "yuv420p":
                raise ValueError("preview codec verification failed")
            expected = (
                [Fraction(i, 1) / rate for i in range(frame_count)]
                if offsets is None
                else [offset * clock for offset in offsets if offset is not None]
            )
            count = 0
            for frame in verified.decode(video):
                if count >= len(expected) or abs(float(frame.pts * frame.time_base - expected[count])) > 1e-6:
                    raise ValueError("preview output timeline verification failed")
                count += 1
            if count != len(expected):
                raise ValueError("preview output decode count differs from Episode")

    @classmethod
    def _playback_key(cls, receipt):
        return f"{cls._prefix(receipt.data, receipt.feature)}/{receipt.file.sha256}.mp4"

    def _cache_playback(self, cache, package, receipt, frames):
        key = self._playback_key(receipt)
        if not receipt.source_reused and receipt.object_key != key:
            raise PackageConflict("preview playback key differs from its receipt")
        with cache.rebuild_lock(key):
            if verified_frames(cache, key, package.receipt, receipt) == frames:
                return key
            if receipt.source_reused and self.storage.head(key) is None:
                with self.files.cache.file(self.storage, receipt.object_key, receipt.file) as path:
                    try:
                        with path.open("rb") as stream:
                            cache.put_object(key, stream, headers={
                                "x-oss-forbid-overwrite": "true", "Content-Type": "video/mp4",
                            })
                    except CacheError as exc:
                        if exc.status != 409:
                            raise
            record_verified(cache, key, package.receipt, receipt, frames)
        return key

    def _prime(self, package, receipt, info):
        cache = local_payload_cache_for(self.storage)
        if cache is not None:
            frames = info.get("hc.media_frame_count", receipt.data.frame_count)
            try:
                self._cache_playback(cache, package, receipt, frames)
            except OSError as exc:
                if exc.errno not in (errno.ENOSPC, errno.EDQUOT):
                    raise
        return receipt

    def playback(self, identity, data_version_id, feature):
        """Resolve verified media. Each caller must still obtain its own grant."""
        cache = local_payload_cache_for(self.storage)
        if cache is not None:
            commit = self.repository.get(identity, data_version_id)
            row = self._row(commit.data, feature)
            if row and row[0] == "READY":
                receipt = PreviewReceipt.model_validate(row[2])
                if (receipt.data != commit.data or receipt.feature != feature
                        or receipt.source_hash != row[1]):
                    raise PackageConflict("preview differs from its committed Episode inputs")
                key = self._playback_key(receipt)
                frames = verified_frames(cache, key, commit, receipt)
                if frames is not None:
                    return receipt, frames, key

        package = self.files.open(identity, data_version_id)
        data = package.receipt.data
        source_details = self._source(package, feature)
        info, _, _, source_hash = source_details
        row = self._row(data, feature)
        if row is None or row[0] != "READY":
            failed = row is not None and row[0] == "FAILED"
            raise problem(
                status=409 if failed else 425,
                code="EPISODE_PREVIEW_FAILED" if failed else "EPISODE_PREVIEW_NOT_READY",
                title="Episode preview unavailable",
                detail="Processing has not published this preview.",
            )
        receipt = self._verified(
            package, feature, row, source_hash, verify_bytes=cache is None,
            source_details=source_details,
        )
        frames = info.get("hc.media_frame_count", data.frame_count)
        key = self._cache_playback(cache, package, receipt, frames) if cache else receipt.object_key
        return receipt, frames, key

    def authorize(self, identity, data_version_id, feature, *, actor_id):
        receipt, frames, preview_key = self.playback(identity, data_version_id, feature)
        if self.signer is None:
            raise RuntimeError("Episode preview URL signer is not configured")
        ttl = timedelta(minutes=5)
        now = datetime.now(timezone.utc)
        url = self.signer(preview_key, expires_in=ttl)
        # Audit contains immutable identities and expiry, never signed credentials.
        with self.repository.transaction() as cursor:
            cursor.execute(
                """INSERT INTO core.audit_events
                (audit_id,organization_id,project_id,region_code,actor_id,action,resource_type,
                 resource_id,request_id,details,occurred_at)
                VALUES (%s,%s,%s,%s,%s,'episode.preview.authorized','EPISODE_DATA_VERSION',
                        %s,%s,%s::jsonb,%s)""",
                (
                    uuid4(),
                    *identity.scope,
                    actor_id,
                    data_version_id,
                    current_request_context().request_id,
                    canonical(
                        {
                            "feature": feature,
                            "data_version_id": data_version_id,
                            "expires_at": (now + ttl).isoformat(),
                        }
                    ).decode(),
                    now,
                ),
            )
        return EpisodePreviewGrant(
            data=receipt.data,
            feature=feature,
            profile_id=PROFILE,
            kind=receipt.kind,
            source_reused=receipt.source_reused,
            source_video_sha256=receipt.source_video_sha256,
            media_sha256=receipt.file.sha256,
            frame_count=frames,
            fps=receipt.fps,
            width=receipt.width,
            height=receipt.height,
            depth_min_m=receipt.depth_min_m,
            depth_max_m=receipt.depth_max_m,
            colorizer=receipt.colorizer,
            media_url=url,
            expires_at=now + ttl,
        )


def _playback_signature(cache, key, commit, receipt, frame_count, stat):
    fields = [
        "episode-playback-v1", key, commit.manifest_sha256, receipt.model_dump(mode="json"),
        frame_count, stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns,
    ]
    return hmac.digest(cache.signing_key, canonical(fields), "sha256").hex()


def verified_frames(cache, key, commit, receipt):
    directory = cache.directory(key)
    with cache.lock(key):
        try:
            marker = json.loads((directory / "playback.json").read_bytes())
            count, proof = marker["frames"], marker["proof"]
            if type(count) is not int or count < 1 or not isinstance(proof, str):
                return None
            stat = (directory / "payload").stat()
            expected = _playback_signature(cache, key, commit, receipt, count, stat)
            return count if hmac.compare_digest(proof, expected) else None
        except (FileNotFoundError, ValueError, TypeError, KeyError):
            return None


def record_verified(cache, key, commit, receipt, frame_count):
    directory = cache.directory(key)
    with cache.lock(key):
        try:
            meta = cache.metadata(key)
        except CacheError as exc:
            raise PackageConflict("local playback copy is missing") from exc
        payload = directory / "payload"
        stat = payload.stat()
        if (
            stat.st_size != receipt.file.size or meta["sha256"] != receipt.file.sha256
            or file_hash(payload) != receipt.file.sha256
        ):
            raise PackageConflict("local playback copy differs from its verified receipt")
        proof = _playback_signature(cache, key, commit, receipt, frame_count, stat)
        temp = directory / ".playback.tmp"
        try:
            temp.write_bytes(canonical({"frames": frame_count, "proof": proof}))
            temp.replace(directory / "playback.json")
        finally:
            temp.unlink(missing_ok=True)
