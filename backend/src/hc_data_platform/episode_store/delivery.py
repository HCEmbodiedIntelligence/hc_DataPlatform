"""Complete-package archives preserve every primary byte, including collected depth."""

import asyncio
import hashlib
import io
import logging
import os
import shutil
import time
import zipfile
from contextlib import nullcontext, suppress
from pathlib import Path
from tempfile import TemporaryDirectory

from hc_data_platform.annotation.selection_ports import AnnotationSelectionPort
from hc_data_platform.core.artifact_tasks import DeliveryLeaseLost, renewing_lease
from hc_data_platform.object_storage.immutable import MultipartImmutableWriter, verify_object
from hc_data_platform.object_storage.models import ObjectIntegrityError
from hc_data_platform.object_storage.ports import ImmutableObjectWriter
from hc_data_platform.security import ScopeGuard

from .collection_delivery import CollectionDelivery
from .collection_delivery_models import CollectionDeliveryPlan, EpisodeDeliveryCandidates
from .collection_records import episode_records, record_document
from .delivery_inventory import inventory_document
from .delivery_models import EpisodeDeliveryDownload, EpisodeDeliveryMember, EpisodeDeliveryPlan
from .delivery_repository import EpisodeDeliveryBusy, failure, public_job, scope_key
from .download_names import dataset_export_name
from .export_file_names import record_files
from .errors import PackageConflict
from .models import canonical, digest

logger = logging.getLogger(__name__)




def delivery_work_directory(packages_directory: Path, *, member_count: int = 1) -> Path:
    """Keep large export scratch directories off the PostgreSQL disk when configured."""
    explicit = (os.environ.get("HC_DELIVERY_WORK_ROOT") or "").strip()
    if explicit:
        return Path(explicit)
    tmpdir = (os.environ.get("TMPDIR") or "").strip()
    if tmpdir and Path(tmpdir).is_dir():
        overflow = (os.environ.get("HC_CACHE_OSS_OVERFLOW_ROOT") or "").strip()
        try:
            free = shutil.disk_usage(tmpdir).free
        except OSError:
            free = 0
        if (
            overflow
            and (member_count > 1200 or free < 20 * 1024**3)
            and Path(overflow).is_dir()
            and os.access(overflow, os.W_OK)
        ):
            return Path(overflow) / "complete-deliveries"
        return Path(tmpdir) / "hc-complete-deliveries"
    return packages_directory / "complete-deliveries"


def delivery_archive_name(repository, plan):
    format_name = "lerobot"
    if isinstance(plan, CollectionDeliveryPlan):
        from .export_formats import from_archive
        format_name = from_archive(plan.archive_format).name
        if format_name == "lerobot":
            format_name = f"lerobot_{plan.modalities}"
    return dataset_export_name(repository, plan, format_name)


def archive_packages(packages, plan, destination, checkpoint, progress, *, pin_totals=lambda *_: None):
    """Write deterministic ZIP64 using fixed inventory and bounded read buffers."""
    count = size = 0
    last_report = time.monotonic()

    def member(archive, name, stream, expected_size, expected_hash):
        nonlocal count, size, last_report
        entry = zipfile.ZipInfo(name, (1980, 1, 1, 0, 0, 0))
        entry.external_attr = 0o100644 << 16
        checksum, read_size = hashlib.sha256(), 0
        with archive.open(entry, "w", force_zip64=True) as output:
            for block in iter(lambda: stream.read(1024**2), b""):
                checkpoint()
                read_size += len(block)
                if read_size > expected_size:
                    raise PackageConflict("archive member exceeds its manifest")
                checksum.update(block)
                output.write(block)
                size += len(block)
                if time.monotonic() - last_report >= 1:
                    progress(count, size)
                    last_report = time.monotonic()
        if read_size != expected_size or checksum.hexdigest() != expected_hash:
            raise PackageConflict("archive member differs from its manifest")
        count += 1
        progress(count, size)

    with zipfile.ZipFile(
        destination, "w", compression=zipfile.ZIP_STORED, allowZip64=True
    ) as archive:
        for selection in plan.members:
            checkpoint()
            package = packages.files.open(selection.data.identity, selection.data.data_version_id)
            if (
                package.receipt.data != selection.data
                or package.receipt.manifest_sha256 != selection.manifest_sha256
            ):
                raise PackageConflict("archive source differs from the frozen plan")
            from .processed_archive import processed_archive

            prepared = (nullcontext((package, False)) if plan.processor_version == "hc-episode-archive/1"
                        else processed_archive(package, destination.parent, checkpoint))
            with prepared as (view, derived):
                for entry in view.manifest.files:
                    with view.file(entry.path) as path, path.open("rb") as stream:
                        member(archive, f"{selection.root}/{entry.path}", stream, entry.size, entry.sha256)
                documents = [("hc/manifest.json", view.manifest)]
                # A local training derivative has a manifest, not a database
                # commit receipt. Its immutable parent receipt is an attachment.
                if not derived:
                    documents.append(("hc/commit.json", package.receipt))
                for name, document in documents:
                    body = canonical(document.model_dump(mode="json"))
                    member(archive, f"{selection.root}/{name}", io.BytesIO(body),
                           len(body), hashlib.sha256(body).hexdigest())
        records = {m.data.data_version_id: m.collection_record for m in plan.members if m.collection_record}
        if records:
            body = record_document(records)
            member(archive, "collection_records.json", io.BytesIO(body), len(body), hashlib.sha256(body).hexdigest())
        body = inventory_document(plan)
        member(
            archive, "delivery.json", io.BytesIO(body), len(body), hashlib.sha256(body).hexdigest()
        )
    pin_totals(count, size)
    from .export_workspace import hash_file_with_checkpoint

    return hash_file_with_checkpoint(destination, checkpoint), destination.stat().st_size


class EpisodeDeliveryService:
    def __init__(self, packages, repository, *, writer: ImmutableObjectWriter | None = None):
        self.packages, self.repository = packages, repository
        self.storage = packages.files.storage
        self.writer = writer if writer is not None else MultipartImmutableWriter(self.storage)
        self.annotations: AnnotationSelectionPort | None = None
        self.collection = CollectionDelivery(self)

    @staticmethod
    def authorize(auth, *, command=False):
        organization, project, region = scope_key()
        ScopeGuard.require(auth, project, region, organization)
        action = "export.create" if command else "export.read"
        for capability in ("dataset_version.read", action):
            auth.require_capability(capability, project, organization)

    def _freeze(self, request):
        records = episode_records(self.repository, scope_key(), request.data, request.export_filter)
        members = []
        for index, data in enumerate(sorted(request.data, key=lambda d: d.data_version_id)):
            if data.identity.scope != scope_key():
                raise PermissionError("delivery data is outside the authorized scope")
            package = self.packages.files.open(data.identity, data.data_version_id)
            if package.receipt.data != data:
                raise PackageConflict("requested data differs from its committed reference")
            metadata_size = sum(
                len(canonical(doc.model_dump(mode="json")))
                for doc in (package.manifest, package.receipt)
            )
            members.append(
                EpisodeDeliveryMember(
                    data=data,
                    collection_record=records.get(data.data_version_id),
                    manifest_sha256=package.receipt.manifest_sha256,
                    root="episode"
                    if request.archive_format == "independent_episode_zip/1"
                    else f"episodes/{index:06d}",
                    file_count=len(package.manifest.files) + 2,
                    byte_count=sum(e.size for e in package.manifest.files) + metadata_size,
                )
            )
        return EpisodeDeliveryPlan(members=tuple(members), archive_format=request.archive_format)

    def filtered_candidates(self, selection, auth, **page):
        from .upload_candidates import candidates

        self.authorize(auth)
        if selection.stage == "annotated":
            org, project, _ = scope_key()
            auth.require_capability("annotation_task.read", project, org)
        return candidates(self.repository, scope_key(), selection, **page)

    def verify_export_filter(self, selection, refs, auth):
        ids = [ref.data_version_id for ref in refs]
        page = self.filtered_candidates(selection, auth, ids=ids, limit=len(ids))
        allowed = {item.data.data_version_id: item.data for item in page.items}
        if any(allowed.get(ref.data_version_id) != ref for ref in refs):
            raise failure("SELECTION_CHANGED", "所选数据的质检、标注状态或上传批次已变化，请刷新后重新选择。")

    def request(self, body, key, auth):
        self.authorize(auth, command=True)
        def freeze():
            if body.export_filter is not None:
                self.verify_export_filter(body.export_filter, body.data, auth)
            plan = self._freeze(body)
            records = {m.data.data_version_id: m.collection_record for m in plan.members if m.collection_record}
            return (plan, sum(m.file_count for m in plan.members) + 1 + bool(records),
                    sum(m.byte_count for m in plan.members) + len(inventory_document(plan))
                    + (len(record_document(records)) if records else 0))

        if body.export_filter is None:
            plan, count, size = freeze()
            row = self.repository.request_delivery(plan, key, auth.subject_id, count, size)
        else:
            row = self.repository.request_frozen(key, auth.subject_id, digest(body.model_dump(mode="json")), freeze)
        if row["status"] == "READY":
            from .delivery_cache import cache_for
            if cache_for(self) is None or self.storage.head(row["artifact_key"]) is not None:
                self._verify_artifact(row)
        return public_job(row, storage=self.storage)

    def request_collection(self, body, key, auth):
        self.authorize(auth, command=True)
        row = self.repository.request_frozen(
            key,
            auth.subject_id,
            body.request_sha256,
            lambda: self.collection.freeze(body, auth),
        )
        self._authorize_plan(public_job(row).plan, auth)
        if row["status"] == "READY":
            from .delivery_cache import cache_for
            if cache_for(self) is None or self.storage.head(row["artifact_key"]) is not None:
                self._verify_artifact(row)
        return public_job(row, storage=self.storage)

    def candidates(
        self,
        dataset_id,
        auth,
        *,
        collection_version_id=None,
        offset=0,
        limit=25,
        data_stage="dataset",
    ):
        self.authorize(auth)
        if data_stage not in {"dataset", "annotated"}:
            raise ValueError("invalid candidate data stage")
        if data_stage == "annotated":
            organization, project, _ = scope_key()
            auth.require_capability("annotation_task.read", project, organization)
        if offset < 0 or not 1 <= limit <= 100:
            raise ValueError("invalid candidate page")
        snapshot = (
            self.packages.collections.get(dataset_id, collection_version_id=collection_version_id)
            if collection_version_id
            else self.packages.collections.current(dataset_id)
        )
        if snapshot is None:
            return EpisodeDeliveryCandidates(
                dataset_id=dataset_id,
                collection_version_id=None,
                version=None,
                items=(),
                total=0,
                legacy_episode_count=0,
                next_offset=None,
            )
        episodes = snapshot.episodes
        if data_stage == "annotated":
            approved = {
                data.data_version_id: data
                for data in self.repository.approved_data_versions(dataset_id)
            }
            # Bind approval to the exact data version, before counting or paginating.
            episodes = tuple(e for e in episodes if approved.get(e.data_version_id) == e)
        entries = [e for e in episodes if e.storage_format == "lerobot_v3"]
        page_items = tuple(entries[offset : offset + limit])
        file_names = (
            self.repository.source_file_names([item.data_version_id for item in page_items])
            if page_items
            else {}
        )
        return EpisodeDeliveryCandidates(
            dataset_id=dataset_id,
            collection_version_id=snapshot.collection_version_id,
            version=snapshot.version,
            items=page_items,
            total=len(entries),
            legacy_episode_count=len(episodes) - len(entries),
            next_offset=offset + limit if offset + limit < len(entries) else None,
            source_file_names=file_names,
        )

    def _authorize_plan(self, plan, auth, *, metadata_only=False):
        if isinstance(plan, CollectionDeliveryPlan):
            self.collection.authorize(plan, auth, metadata_only=metadata_only)

    def status(self, job_id, auth):
        organization, project, region = scope_key()
        ScopeGuard.require(auth, project, region, organization)
        auth.require_capability("export.read", project, organization)
        job = public_job(self.repository.get_job(job_id), storage=self.storage)
        self._authorize_plan(job.plan, auth, metadata_only=True)
        return job

    def list(self, auth, **page):
        organization, project, region = scope_key()
        ScopeGuard.require(auth, project, region, organization)
        auth.require_capability("export.read", project, organization)
        jobs = self.repository.list_jobs(
            **page,
            include_annotated=auth.has_capability("annotation_task.read", project, organization),
            storage=self.storage,
        )
        for job in jobs:
            self._authorize_plan(job.plan, auth, metadata_only=True)
        return jobs

    def command(self, job_id, generation, auth, *, retry):
        self.authorize(auth, command=True)
        self._authorize_plan(public_job(self.repository.get_job(job_id)).plan, auth)
        updated = public_job(
            self.repository.command(job_id, generation, auth.subject_id, retry=retry),
            storage=self.storage,
        )
        if not retry and updated.status == "CANCELLED":
            from .export_workspace import cleanup_job_workspace, job_workspace_directory

            cleanup_job_workspace(
                job_workspace_directory(
                    self.packages.directory,
                    job_id,
                    generation,
                    member_count=len(updated.plan.members),
                )
            )
        return updated

    def _verify_artifact(self, row, checkpoint=lambda: None):
        from .delivery_cache import cache_for

        cache = cache_for(self)
        if cache is not None and "read_chunks" not in vars(self.storage):
            from hc_data_platform.storage.local_cache import CacheError

            checkpoint()
            try:
                head = cache.head_object(row["artifact_key"])
                payload_path = cache.directory(row["artifact_key"]) / "payload"
                if (
                    head.content_length != row["size_bytes"]
                    or not payload_path.is_file()
                    or payload_path.stat().st_size != row["size_bytes"]
                ):
                    raise PackageConflict("object missing or wrong size")
            except (CacheError, FileNotFoundError) as exc:
                raise PackageConflict("object missing or wrong size") from exc
            if head.headers.get("x-oss-meta-sha256") != row["artifact_sha256"]:
                raise PackageConflict("object hash mismatch; existing objects are never overwritten")
            return
        bucket = getattr(self.storage, "_bucket", None)
        artifact_key = row.get("artifact_key") or ""
        artifact_sha = row.get("artifact_sha256") or ""
        if (
            cache is None
            and "read_chunks" not in vars(self.storage)
            and getattr(bucket, "remote_only", False)
            and len(artifact_sha) == 64
            and artifact_key.endswith(f"/{artifact_sha}.zip")
        ):
            checkpoint()
            head = self.storage.head(artifact_key)
            if head is None or head.size != row["size_bytes"]:
                raise PackageConflict("object missing or wrong size")
            return
        try:
            verify_object(
                self.storage,
                row["artifact_key"],
                row["size_bytes"],
                row["artifact_sha256"],
                checkpoint=checkpoint,
            )
        except ObjectIntegrityError as exc:
            raise PackageConflict(str(exc)) from exc

    def require_download(self, auth, data):
        org, project, region = scope_key()
        ScopeGuard.require(auth, project, region, org)
        action = auth.resource_action("export.download",
            (f"version:{data.data_version_id}", f"dataset:{data.identity.dataset_id}"), project, org)
        auth.require_capability(action, project, org)

    def ready_archive(self, job_id, auth, export_filter=None):
        org, project, region = scope_key()
        ScopeGuard.require(auth, project, region, org)
        row = self.repository.get_job(job_id)
        for member in public_job(row).plan.members:
            self.require_download(auth, member.data)
        self._authorize_plan(public_job(row).plan, auth)
        if row["status"] != "READY":
            raise failure("NOT_READY", "Wait for packaging or retry a failed delivery.")
        if export_filter is not None:
            self.verify_export_filter(export_filter, [m.data for m in public_job(row).plan.members], auth)
        if self.repository.has_retired_members(public_job(row).plan.members):
            raise failure("QC_RETIRED", "导出包含复检失败且已移除的训练数据。", 410)
        from .delivery_cache import ensure_cached

        ensure_cached(self, row)
        plan = public_job(row).plan
        return row, delivery_archive_name(self.repository, plan)

    def record_archive_access(self, row, name, auth):
        plan = public_job(row).plan
        record_files(self.repository, [(name, m.data.data_version_id) for m in plan.members])
        self.repository.audit_download(row, auth.subject_id)

    def record_oss_export(self, row, *, oss_uri: str, filename: str, size_bytes: int | None, auth):
        self.repository.record_oss_export(
            row, oss_uri=oss_uri, filename=filename, size_bytes=size_bytes, actor_id=auth.subject_id
        )

    def download(self, job_id, auth, export_filter=None):
        row, name = self.ready_archive(job_id, auth, export_filter)
        self._verify_artifact(row)
        url = self.storage.presign_read(
            row["artifact_key"], 300, download_name=name
        )
        self.record_archive_access(row, name, auth)
        return EpisodeDeliveryDownload(
            job_id=job_id,
            artifact_sha256=row["artifact_sha256"],
            size_bytes=row["size_bytes"],
            url=url,
        )

    def _verify_plan_receipts(self, plan):
        scope = scope_key()
        for selection in plan.members:
            if selection.data.identity.scope != scope:
                raise PackageConflict("delivery plan is outside worker scope")
        prefetched = {}
        if len(plan.members) > 1 and callable(getattr(self.packages.repository, "transaction", None)):
            from .collection_prefetch import _batch_load_receipts

            prefetched = _batch_load_receipts(
                self.packages.repository, scope, [m.data for m in plan.members]
            )
        for selection in plan.members:
            receipt = prefetched.get(selection.data.data_version_id)
            if receipt is None:
                receipt = self.packages.repository.get(
                    selection.data.identity, selection.data.data_version_id
                )
            if (
                receipt.data != selection.data
                or receipt.manifest_sha256 != selection.manifest_sha256
            ):
                raise PackageConflict("delivery package receipt changed")

    def _run_finalize(self, row, plan, job_id, generation, work_dir, checkpoint):
        if row["artifact_key"] and self.storage.head(row["artifact_key"]) is not None:
            self._verify_artifact(row, checkpoint)
            self.repository.finish(row)
            return
        work_dir.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(prefix="assemble-", dir=work_dir) as temporary:
            archive = Path(temporary) / "delivery.zip"
            file_names = []
            if isinstance(plan, CollectionDeliveryPlan):
                checksum, size = self.collection.build(
                    plan,
                    Path(temporary),
                    archive,
                    row,
                    checkpoint,
                    file_names=file_names,
                    work_dir=work_dir,
                )
            else:
                self.repository.phase(row, "archiving")
                checksum, size = archive_packages(
                    self.packages,
                    plan,
                    archive,
                    checkpoint,
                    lambda files, size: self.repository.progress(row, files, size),
                    pin_totals=lambda files, size: self.repository.pin_totals(row, files, size),
                )
            key = f"episode-deliveries/{digest(scope_key())}/{job_id}/{checksum}.zip"
            if not isinstance(plan, CollectionDeliveryPlan):
                with zipfile.ZipFile(archive) as built:
                    entries = built.namelist()
                    for member in plan.members:
                        file_names.extend(
                            (p, member.data.data_version_id)
                            for p in entries
                            if p.startswith(member.root + "/")
                        )
            record_files(self.repository, file_names)
            self.repository.pin_artifact(row, key, checksum, size)
            row.update(artifact_key=key, artifact_sha256=checksum, size_bytes=size)
            self.repository.phase(row, "uploading")
            self._upload(archive, row, checkpoint)
            self.repository.finish(row)

    def _handle_terminal_error(self, row, exc, work_dir):
        from .export_workspace import cleanup_job_workspace

        code = (
            "EPISODE_DELIVERY_INTEGRITY_FAILED"
            if isinstance(exc, PackageConflict)
            else "EPISODE_DELIVERY_PACKAGING_FAILED"
        )
        logger.warning("Complete Episode delivery failed (%s)", type(exc).__name__)
        with suppress(DeliveryLeaseLost):
            self.repository.finish(row, error_code=code)
        cleanup_job_workspace(work_dir)

    def generate(self, job_id, generation):
        from .export_workspace import cleanup_job_workspace, job_workspace_directory, sweep_stale_workspaces

        row = self.repository.claim(job_id, generation)
        if row is None:
            return
        work_dir = None
        try:
            with renewing_lease(self.repository, row) as checkpoint:
                plan = public_job(row).plan
                self._verify_plan_receipts(plan)
                work_dir = job_workspace_directory(
                    self.packages.directory, job_id, generation, member_count=len(plan.members)
                )
                sweep_stale_workspaces(work_dir.parent)
                self._run_finalize(row, plan, job_id, generation, work_dir, checkpoint)
            cleanup_job_workspace(work_dir)
        except DeliveryLeaseLost:
            current = self.repository.get_job(job_id)
            if current["generation"] == generation and current["status"] in {"PENDING", "RUNNING"}:
                raise EpisodeDeliveryBusy("delivery awaits lease recovery") from None
        except Exception as exc:
            self._handle_terminal_error(row, exc, work_dir)

    def prepare_workflow_shards(self, job_id, generation, lease_token: str):
        import math
        from uuid import UUID

        from .export_workspace import (
            cleanup_job_workspace,
            job_workspace_directory,
            sweep_stale_workspaces,
            touch_workspace_heartbeat,
        )

        row = self.repository.claim_or_rejoin(job_id, generation, lease_token=UUID(lease_token))
        if row is None:
            return {"status": "not_claimable", "shards": []}
        work_dir = None
        try:
            with renewing_lease(self.repository, row) as checkpoint:
                plan = public_job(row).plan
                self._verify_plan_receipts(plan)
                work_dir = job_workspace_directory(
                    self.packages.directory, job_id, generation, member_count=len(plan.members)
                )
                if row["artifact_key"] and self.storage.head(row["artifact_key"]) is not None:
                    self._verify_artifact(row, checkpoint)
                    self.repository.finish(row)
                    cleanup_job_workspace(work_dir)
                    return {"status": "ready", "shards": []}
                sweep_stale_workspaces(work_dir.parent)
                work_dir.mkdir(parents=True, exist_ok=True)
                touch_workspace_heartbeat(work_dir, force=True)
                self.repository.phase(row, "projecting")
                total = len(plan.members)
                if not isinstance(plan, CollectionDeliveryPlan) or total < 8:
                    return {"status": "prepared", "shards": []}
                shard_size = max(4, min(24, math.ceil(total / 8)))
                shards = [
                    [start, min(total, start + shard_size)]
                    for start in range(0, total, shard_size)
                ]
                return {"status": "prepared", "shards": shards}
        except DeliveryLeaseLost:
            current = self.repository.get_job(job_id)
            if current["generation"] == generation and current["status"] in {"PENDING", "RUNNING"}:
                raise EpisodeDeliveryBusy("delivery awaits lease recovery") from None
            return {"status": "cancelled", "shards": []}

    def build_workflow_shard(
        self,
        job_id,
        generation,
        lease_token: str,
        start_index: int,
        end_index: int,
        *,
        on_heartbeat=None,
    ) -> int:
        from uuid import UUID

        from .export_workspace import job_workspace_directory, touch_workspace_heartbeat

        row = self.repository.claim_or_rejoin(job_id, generation, lease_token=UUID(lease_token))
        if row is None:
            return 0
        try:
            with renewing_lease(self.repository, row) as lease_checkpoint:
                plan = public_job(row).plan
                work_dir = job_workspace_directory(
                    self.packages.directory, job_id, generation, member_count=len(plan.members)
                )
                work_dir.mkdir(parents=True, exist_ok=True)
                touch_workspace_heartbeat(work_dir)

                def _cp():
                    lease_checkpoint()
                    touch_workspace_heartbeat(work_dir)
                    if on_heartbeat is not None:
                        on_heartbeat()

                return self.collection.prebuild_shard(plan, work_dir, start_index, end_index, _cp)
        except DeliveryLeaseLost:
            current = self.repository.get_job(job_id)
            if current["generation"] == generation and current["status"] in {"PENDING", "RUNNING"}:
                raise EpisodeDeliveryBusy("delivery awaits lease recovery") from None
            return 0

    def finalize_workflow_delivery(self, job_id, generation, lease_token: str, *, on_heartbeat=None) -> str:
        from uuid import UUID

        from .export_workspace import cleanup_job_workspace, job_workspace_directory

        row = self.repository.claim_or_rejoin(job_id, generation, lease_token=UUID(lease_token))
        if row is None:
            return "not_claimable"
        work_dir = None
        try:
            with renewing_lease(self.repository, row) as lease_checkpoint:
                plan = public_job(row).plan
                work_dir = job_workspace_directory(
                    self.packages.directory, job_id, generation, member_count=len(plan.members)
                )

                def _cp():
                    lease_checkpoint()
                    if on_heartbeat is not None:
                        on_heartbeat()

                self._run_finalize(row, plan, job_id, generation, work_dir, _cp)
            cleanup_job_workspace(work_dir)
            return "ready"
        except DeliveryLeaseLost:
            current = self.repository.get_job(job_id)
            if current["generation"] == generation and current["status"] in {"PENDING", "RUNNING"}:
                raise EpisodeDeliveryBusy("delivery awaits lease recovery") from None
            return "cancelled"
        except Exception as exc:
            self._handle_terminal_error(row, exc, work_dir)
            return "failed"

    def fail_workflow_delivery(self, job_id, generation, lease_token: str, error_code: str) -> None:
        from uuid import UUID

        from .export_workspace import cleanup_job_workspace, job_workspace_directory

        row = self.repository.claim_or_rejoin(job_id, generation, lease_token=UUID(lease_token))
        if row is None:
            return
        plan = public_job(row).plan
        work_dir = job_workspace_directory(
            self.packages.directory, job_id, generation, member_count=len(plan.members)
        )
        with suppress(DeliveryLeaseLost):
            self.repository.finish(row, error_code=error_code)
        cleanup_job_workspace(work_dir)

    def _upload(self, path, row, checkpoint):
        try:
            with path.open("rb") as source:
                self.writer.write_immutable(
                    row["artifact_key"],
                    source,
                    size=row["size_bytes"],
                    sha256=row["artifact_sha256"],
                    checkpoint=checkpoint,
                    progress=lambda count: self.repository.leased_update(
                        row, "uploaded_bytes=%s", (count,)
                    ),
                )
        except ObjectIntegrityError as exc:
            raise PackageConflict(str(exc)) from exc


class EpisodeDeliveryOutboxHandler:
    EVENT_TYPE = "episode.delivery.requested.v1"

    def __init__(self, service, *, temporal_client=None, task_queue: str | None = None):
        self.service = service
        self.temporal_client = temporal_client
        self.task_queue = task_queue

    async def __call__(self, event):
        payload = event.payload
        if (
            event.event_type != self.EVENT_TYPE
            or event.schema_version != 1
            or event.aggregate_type != "episode_delivery"
            or (event.organization_id, event.project_id, event.region_code) != scope_key()
            or set(payload) != {"job_id", "generation"}
            or type(payload["generation"]) is not int
            or payload["generation"] < 1
            or event.aggregate_id != payload["job_id"]
        ):
            raise ValueError("invalid complete Episode delivery event")
        self.service.repository.validate_event(event)
        if self.temporal_client is not None and self.task_queue:
            from temporalio.exceptions import WorkflowAlreadyStartedError

            from hc_data_platform.workflow.delivery_workflow import (
                EPISODE_DELIVERY_WORKFLOW,
                EpisodeDeliveryWorkflowInput,
            )

            org, proj, region = scope_key()
            wf_id = f"episode-delivery:{digest(scope_key())}:{payload['job_id']}:g{payload['generation']}"
            try:
                await self.temporal_client.start_workflow(
                    EPISODE_DELIVERY_WORKFLOW,
                    EpisodeDeliveryWorkflowInput(
                        organization_id=org,
                        project_id=proj,
                        region_code=region,
                        job_id=payload["job_id"],
                        generation=payload["generation"],
                    ),
                    id=wf_id,
                    task_queue=self.task_queue,
                )
            except WorkflowAlreadyStartedError:
                return
            return
        await asyncio.to_thread(self.service.generate, payload["job_id"], payload["generation"])
