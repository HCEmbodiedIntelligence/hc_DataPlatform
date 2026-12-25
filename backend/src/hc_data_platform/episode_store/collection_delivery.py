"""Collection freezing/archiving on the existing scoped Episode delivery outbox."""

import hashlib
import inspect
import io
import json
import time
import zipfile
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context

from hc_data_platform.annotation.delivery_models import RequestAnnotationDelivery
from hc_data_platform.security import AuthContext, ScopeGuard

from .collection_delivery_models import (
    CollectionDeliveryMember,
    CollectionDeliveryPlan,
)
from .collection_export import (
    CollectionSource,
    contract,
    preflight,
    selected_info,
)
from .collection_prefetch import (
    _batch_load_frozen_annotations,
    _batch_load_receipts,
    _batch_load_worker_annotations,
    _open_fast_package,
    _resolve_approved_exclusions,
    _resolve_episode_skus,
    _resolve_robot_types,
    _resolve_task_metadata_for_versions,
)
from .collection_records import episode_records, record_document
from .delivery_inventory import inventory_document
from .delivery_repository import failure, scope_key
from .errors import PackageConflict
from .models import canonical, digest


class CollectionDelivery:
    def __init__(self, owner):
        self.owner = owner

    def authorize(self, plan, auth, *, metadata_only=False):
        annotated = [member for member in plan.members if member.annotation is not None]
        if not annotated:
            return
        if self.owner.annotations is None:
            raise failure(
                "ANNOTATIONS_UNAVAILABLE", "Annotation delivery is not configured.", 503
            )
        tx = getattr(self.owner.repository, "transaction", None)
        if len(annotated) > 1 and callable(tx) and hasattr(self.owner.annotations, "files"):
            organization, project, region = scope_key()
            ScopeGuard.require(auth, project, region, organization)
            capability = "annotation_task.read" if metadata_only else "export.download"
            auth.require_capability(capability, project, organization)
            cm = tx()
            if hasattr(cm, "__enter__") and hasattr(cm, "__exit__"):
                task_ids = sorted({member.annotation.binding.task_id for member in annotated})
                with cm as cursor:
                    cursor.execute(
                        """SELECT task_id, data_ref
                        FROM annotation.annotation_tasks
                        WHERE organization_id=%s AND project_id=%s AND region_code=%s
                          AND task_id = ANY(%s)""",
                        (organization, project, region, task_ids),
                    )
                    rows = cursor.fetchall()
                if isinstance(rows, (list, tuple)):
                    refs_by_task = {
                        str(row[0]): row[1]
                        for row in rows
                        if isinstance(row, (list, tuple)) and len(row) == 2
                    }
                    missing = [
                        member
                        for member in annotated
                        if member.annotation.binding.task_id not in refs_by_task
                        or refs_by_task[member.annotation.binding.task_id] is None
                    ]
                    if not missing:
                        for member in annotated:
                            expected = member.data.model_dump(mode="json")
                            if refs_by_task[member.annotation.binding.task_id] != expected:
                                raise PackageConflict(
                                    "selected annotation task differs from collection data"
                                )
                        return
        for member in annotated:
            task = self.owner.annotations.authorize(
                member.annotation.binding.task_id, auth, metadata_only=metadata_only
            )
            if task.data_ref != member.data:
                raise PackageConflict("selected annotation task differs from collection data")

    def freeze(self, body, auth):
        if body.export_filter is not None:
            self.owner.verify_export_filter(body.export_filter, [m.data for m in body.members], auth)
        from .export_formats import (
            CLEAN_LEROBOT_ARCHIVES,
            TRAINING_LEROBOT_ARCHIVES,
            WAIST_SELECTABLE_LEROBOT_ARCHIVES,
        )

        adapter = body.adapter
        if body.modalities == "auto":
            modalities = "rgb" if adapter.archive in {"lerobot_collection_zip/3", "lerobot_collection_zip/4", "lerobot_collection_zip/5"} else "rgbd"
        else:
            modalities = body.modalities
        members, sources, preselected = [], [], {}
        records = episode_records(self.owner.repository, scope_key(), [m.data for m in body.members], body.export_filter)
        approved_exclusions_by_version = _resolve_approved_exclusions(
            self.owner.repository,
            scope_key(),
            [m.data for m in body.members if m.annotation is None],
        )
        ordered = sorted(body.members, key=lambda m: m.data.data_version_id)
        scope = scope_key()
        pass_parent_manifest = (
            self.owner.annotations is not None
            and "parent_manifest_sha256"
            in inspect.signature(self.owner.annotations.freeze_selection).parameters
        )
        files_svc = getattr(getattr(self.owner, "packages", None), "files", None)
        storage = getattr(self.owner, "storage", None)
        fast_batch = (
            len(ordered) > 1
            and callable(getattr(self.owner.repository, "transaction", None))
            and files_svc is not None
            and hasattr(files_svc, "cache")
            and hasattr(files_svc.cache, "read_verified_bytes")
            and "open" not in vars(files_svc)
            and storage is not None
            and "read_chunks" not in vars(storage)
        )
        prefetched_receipts = {}
        prefetched_annotations = {}
        if fast_batch:
            receipt_repo = getattr(files_svc, "repository", None) or self.owner.repository
            prefetched_receipts = _batch_load_receipts(
                receipt_repo, scope, [m.data for m in ordered]
            )
            annotated_members = [m for m in ordered if m.annotation is not None]
            if annotated_members and self.owner.annotations is not None and hasattr(self.owner.annotations, "files"):
                prefetched_annotations = _batch_load_frozen_annotations(
                    self.owner.repository, scope, annotated_members, auth
                )
        pkg_storage = getattr(files_svc, "storage", None) or storage

        def _freeze_member(selected):
            data = selected.data
            if data.identity.scope != scope:
                raise PermissionError("collection selection differs from authorized scope")
            receipt = prefetched_receipts.get(data.data_version_id) if fast_batch else None
            if receipt is not None:
                package = _open_fast_package(receipt, data, pkg_storage, files_svc.cache)
            else:
                package = self.owner.packages.files.open(data.identity, data.data_version_id)
            if package.receipt.data != data:
                raise PackageConflict("collection data differs from its committed reference")
            if adapter.name in {"mcap", "holobrain"}:
                from .normalized_export import selected_source

                selected_source(package, holobrain=adapter.name == "holobrain", storage=self.owner.storage)
            if adapter.name == "hc_lerobot":
                from .original_export import require_original_mcap

                require_original_mcap(package)
            elif adapter.originals:
                from .original_export import originals

                originals(package, self.owner.storage)
            calibration = None
            if adapter.name == "lerobot" and adapter.archive not in CLEAN_LEROBOT_ARCHIVES:
                from .camera_calibration import freeze_camera_calibration

                calibration = freeze_camera_calibration(
                    package, self.owner.repository.connections, modalities
                )
            annotation = None
            if selected.annotation is not None:
                if self.owner.annotations is None:
                    raise failure(
                        "ANNOTATIONS_UNAVAILABLE", "Annotation delivery is not configured.", 503
                    )
                fast_ann = (
                    prefetched_annotations.get((selected.annotation.task_id, selected.annotation.revision))
                    if fast_batch
                    else None
                )
                if fast_ann is not None:
                    from hc_data_platform.annotation.delivery_models import AnnotationDeliveryPlan
                    from hc_data_platform.annotation.revision_models import ReviewReference
                    from hc_data_platform.annotation.subtasks import (
                        SubtaskProjection,
                        SubtaskProjectionError,
                    )
                    from hc_data_platform.core.errors import problem

                    ann_bytes = files_svc.cache.read_verified_bytes(
                        self.owner.annotations.files.storage,
                        fast_ann["object_key"],
                        expected_sha256=fast_ann["content_sha256"],
                        expected_size=fast_ann["size_bytes"],
                        max_bytes=64 * 1024**2,
                    )
                    try:
                        projection = SubtaskProjection.freeze(
                            json.loads(ann_bytes),
                            data,
                            fast_ann["content_sha256"],
                            selected.annotation.track,
                        )
                    except SubtaskProjectionError as exc:
                        raise problem(
                            status=422,
                            code=exc.code,
                            title="Invalid subtask selection",
                            detail=str(exc),
                            details={"annotation_ids": list(exc.annotation_ids)},
                        ) from exc
                    review = fast_ann["review"] if fast_ann["approved"] else None
                    submission = fast_ann["submission"] if fast_ann["approved"] else None
                    annotation = AnnotationDeliveryPlan(
                        binding=projection.binding,
                        annotation_size=len(ann_bytes),
                        review=ReviewReference(
                            status="APPROVED" if fast_ann["approved"] else "UNREVIEWED",
                            review_id=review.review_id if review is not None else None,
                            submission_id=submission.submission_id if submission is not None else None,
                        ),
                        approval=review,
                        submission=submission,
                        parent_manifest_sha256=package.receipt.manifest_sha256,
                    )
                else:
                    task = self.owner.annotations.authorize(selected.annotation.task_id, auth)
                    if task.data_ref != data:
                        raise PackageConflict("selected annotation is bound to different data")
                    if task.current_revision != selected.annotation.revision:
                        raise failure(
                            "ANNOTATION_CHANGED", "当前标注已更新，请刷新后重新确认导出。", 409
                        )
                    freeze_kwargs = (
                        {"parent_manifest_sha256": package.receipt.manifest_sha256}
                        if pass_parent_manifest
                        else {}
                    )
                    selection = self.owner.annotations.freeze_selection(
                        selected.annotation.task_id,
                        RequestAnnotationDelivery(
                            **selected.annotation.model_dump(exclude={"task_id"})
                        ),
                        auth,
                        **freeze_kwargs,
                    )
                    annotation = selection.plan
            sel_tuple = selected_info(package, modalities)
            _, depth, _ = sel_tuple
            evidence = package.document("hc/modalities.json")["depth"]
            profiles = {
                feature: package.document(evidence[feature]["evidence_path"] + "/profile.json")[
                    "profile_sha256"
                ]
                for feature in depth
                if modalities == "rgbd"
            }
            member = CollectionDeliveryMember(
                data=data,
                manifest_sha256=package.receipt.manifest_sha256,
                annotation=annotation,
                camera_calibration=calibration,
                collection_record=records.get(data.data_version_id),
                selected_depth_profiles=profiles,
                excluded_depth_features=tuple(sorted(depth))
                if modalities == "rgb"
                else (),
                approved_exclusions=(
                    approved_exclusions_by_version.get(data.data_version_id, ())
                    if annotation is None
                    else ()
                ),
            )
            return member, CollectionSource(package), id(package), sel_tuple

        if len(ordered) > 1:
            workers = min(48 if fast_batch else 6, len(ordered))
            with ThreadPoolExecutor(max_workers=workers) as pool:
                futures = [
                    pool.submit(copy_context().run, _freeze_member, item)
                    for item in ordered
                ]
                frozen_items = [future.result() for future in futures]
        else:
            frozen_items = [_freeze_member(selected) for selected in ordered]
        for member, source_item, package_id, sel_tuple in frozen_items:
            members.append(member)
            sources.append(source_item)
            preselected[package_id] = sel_tuple
        if adapter.homogeneous:
            # freeze() has resolved the annotation plan but has no worker snapshot yet.
            # Explicit intervals must use the same selection processor on replay.
            from .exports.normalized_lerobot import PROCESSOR as selected_processor

            has_intervals = any(m.annotation and m.annotation.binding.track.annotation_ids for m in members)
            _, _, metadata = preflight(
                sources,
                modalities,
                processor_version=selected_processor if has_intervals else None,
                preselected=preselected,
            )
        return (
            CollectionDeliveryPlan(
                members=tuple(members),
                modalities=modalities,
                contract_sha256=digest(contract(metadata.info))
                if adapter.homogeneous
                else digest(
                    [
                        {"data": m.data.data_version_id, "manifest": m.manifest_sha256}
                        for m in members
                    ]
                ),
                processor_version=metadata.processor_version
                if adapter.homogeneous
                else "hc-export/1",
                reader_version=adapter.reader_version,
                archive_format=adapter.archive,
                merge_gripper_into_action=(
                    body.merge_gripper_into_action
                    if adapter.archive in TRAINING_LEROBOT_ARCHIVES
                    else None
                ),
                include_waist=(
                    body.include_waist
                    if adapter.archive in WAIST_SELECTABLE_LEROBOT_ARCHIVES
                    else None
                ),
                val_split_ratio=(
                    body.val_split_ratio
                    if body.val_split_ratio is not None
                    and body.val_split_ratio > 0
                    and adapter.archive in TRAINING_LEROBOT_ARCHIVES
                    else None
                ),
                task_instruction_lang=(
                    "zh"
                    if body.task_instruction_lang == "zh"
                    and adapter.archive in TRAINING_LEROBOT_ARCHIVES
                    else None
                ),
            ),
            None,
            None,
        )

    def sources(self, plan):
        from .export_formats import from_archive

        adapter = from_archive(plan.archive_format)
        if not adapter.homogeneous and plan.contract_sha256 != digest(
            [{"data": m.data.data_version_id, "manifest": m.manifest_sha256} for m in plan.members]
        ):
            raise PackageConflict("export source inventory differs from frozen contract")
        # Worker identity is constructed only after the persisted outbox event is verified.
        organization, project, region = scope_key()
        auth = AuthContext(
            subject_id="collection-delivery-worker",
            service_identity=True,
            capabilities=frozenset({"annotation_task.read", "export.download"}),
            organization_ids=frozenset({organization}),
            project_ids=frozenset({project}),
            region_codes=frozenset({region}),
            scope_pairs=frozenset({(project, region)}),
            organization_scope_triples=frozenset({(organization, project, region)}),
        )
        files_svc = getattr(getattr(self.owner, "packages", None), "files", None)
        storage = getattr(self.owner, "storage", None)
        scope = (organization, project, region)
        fast_batch = (
            len(plan.members) > 1
            and callable(getattr(getattr(self.owner, "repository", None), "transaction", None))
            and files_svc is not None
            and hasattr(files_svc, "cache")
            and hasattr(files_svc.cache, "read_verified_bytes")
            and "open" not in vars(files_svc)
            and storage is not None
            and "read_chunks" not in vars(storage)
        )
        prefetched_receipts = {}
        prefetched_worker_anns = {}
        if fast_batch:
            receipt_repo = getattr(files_svc, "repository", None) or self.owner.repository
            prefetched_receipts = _batch_load_receipts(
                receipt_repo, scope, [m.data for m in plan.members]
            )
            annotated_members = [m for m in plan.members if m.annotation is not None]
            if annotated_members and self.owner.annotations is not None and hasattr(self.owner.annotations, "files"):
                prefetched_worker_anns = _batch_load_worker_annotations(
                    self.owner.repository, scope, annotated_members
                )
        pkg_storage = getattr(files_svc, "storage", None) or storage

        def _load_source(member):
            receipt = prefetched_receipts.get(member.data.data_version_id) if fast_batch else None
            if receipt is not None:
                package = _open_fast_package(receipt, member.data, pkg_storage, files_svc.cache)
            else:
                package = self.owner.packages.files.open(
                    member.data.identity, member.data.data_version_id
                )
            if (
                package.receipt.data != member.data
                or package.receipt.manifest_sha256 != member.manifest_sha256
            ):
                raise PackageConflict("collection source differs from frozen plan")
            annotation, track, review = None, None, None
            if member.annotation is not None:
                selected = member.annotation
                fast_ann = (
                    prefetched_worker_anns.get(
                        (
                            selected.binding.task_id,
                            selected.binding.revision,
                            selected.binding.annotation_file_sha256,
                        )
                    )
                    if fast_batch
                    else None
                )
                if fast_ann is not None:
                    from hc_data_platform.annotation.revision_models import RevisionFileDownload

                    ann_bytes = files_svc.cache.read_verified_bytes(
                        self.owner.annotations.files.storage,
                        fast_ann["object_key"],
                        expected_sha256=selected.binding.annotation_file_sha256,
                        expected_size=selected.annotation_size,
                        max_bytes=64 * 1024**2,
                    )
                    annotation = RevisionFileDownload(
                        ann_bytes,
                        fast_ann["file"],
                        selected.review.status == "APPROVED",
                        selected.review.review_id,
                        selected.review.submission_id,
                        object_key=fast_ann["object_key"],
                    )
                else:
                    annotation = self.owner.annotations.snapshot_for_plan(selected, auth)
                track = selected.binding.track
                review = {
                    "format": "hc-annotation-review/1",
                    "review": selected.review.model_dump(mode="json"),
                    "approval": selected.approval.model_dump(mode="json")
                    if selected.approval
                    else None,
                    "submission": selected.submission.model_dump(mode="json")
                    if selected.submission
                    else None,
                }
            sel_tuple = selected_info(package, plan.modalities)
            _, depth, _ = sel_tuple
            evidence = package.document("hc/modalities.json")["depth"]
            profiles = {
                feature: package.document(evidence[feature]["evidence_path"] + "/profile.json")[
                    "profile_sha256"
                ]
                for feature in depth
                if plan.modalities == "rgbd"
            }
            if (
                profiles != member.selected_depth_profiles
                or (tuple(sorted(depth)) if plan.modalities == "rgb" else ())
                != member.excluded_depth_features
            ):
                raise PackageConflict("collection depth selection differs from frozen plan")
            source = CollectionSource(
                package,
                annotation,
                track,
                review,
                member.camera_calibration,
                approved_exclusions=tuple(
                    (span.start_step, span.end_step) for span in member.approved_exclusions
                ),
            )
            return source, id(package), sel_tuple

        if fast_batch:
            with ThreadPoolExecutor(max_workers=min(32, len(plan.members))) as pool:
                futures = [
                    pool.submit(copy_context().run, _load_source, member)
                    for member in plan.members
                ]
                loaded = [future.result() for future in futures]
        else:
            loaded = [_load_source(member) for member in plan.members]
        result, preselected = [], {}
        for source, pkg_id, sel_tuple in loaded:
            result.append(source)
            preselected[pkg_id] = sel_tuple
        from .export_formats import TRAINING_LEROBOT_ARCHIVES

        repo = getattr(self.owner, "repository", None)
        robot_types = _resolve_robot_types(
            repo,
            organization,
            {s.package.manifest.input.robot_id for s in result},
        )
        task_meta = (
            _resolve_task_metadata_for_versions(
                repo,
                scope_key(),
                [m.data for m in plan.members],
                preferred_lang=(getattr(plan, "task_instruction_lang", None) or "en"),
            )
            if adapter.archive in TRAINING_LEROBOT_ARCHIVES
            else {}
        )
        episode_skus = (
            _resolve_episode_skus(
                repo, scope_key(), [m.data for m in plan.members], task_meta
            )
            if adapter.archive in TRAINING_LEROBOT_ARCHIVES and getattr(plan, "val_split_ratio", None)
            else {}
        )
        if robot_types or task_meta or episode_skus:
            result = [
                CollectionSource(
                    s.package,
                    s.annotation_file,
                    s.track,
                    s.review_document,
                    s.camera_calibration,
                    robot_type=robot_types.get(s.package.manifest.input.robot_id),
                    approved_exclusions=s.approved_exclusions,
                    task_instruction=(
                        task_meta.get(s.package.receipt.data.data_version_id, {}).get("task_instruction")
                    ),
                    sku_key=episode_skus.get(s.package.receipt.data.data_version_id),
                )
                for s in result
            ]
        if adapter.homogeneous:
            _, _, metadata = preflight(
                result,
                plan.modalities,
                processor_version=plan.processor_version,
                preselected=preselected,
            )
            if digest(contract(metadata.info)) != plan.contract_sha256:
                raise PackageConflict("collection contract differs from frozen plan")
        return result

    def build(self, plan, directory, archive_path, row, checkpoint, *, file_names=None, cache_receipt=False, work_dir=None):
        self.owner.repository.phase(row, "projecting")
        root = directory / "collection"
        from .export_formats import CLEAN_LEROBOT_ARCHIVES, MCAP_PAYLOAD_ARCHIVES, from_archive

        adapter = from_archive(plan.archive_format)
        mcap_payload = plan.archive_format in MCAP_PAYLOAD_ARCHIVES
        omit_manifest = adapter.standalone_dataset or mcap_payload
        omit_records = mcap_payload or plan.archive_format in CLEAN_LEROBOT_ARCHIVES
        private_files = plan.archive_format in {"mcap_collection_zip/9", *MCAP_PAYLOAD_ARCHIVES}
        skip_writer_hash = private_files or (
            omit_manifest and "hash_files" in inspect.signature(adapter.writer).parameters
        )
        writer_params = inspect.signature(adapter.writer).parameters
        effective_work_dir = work_dir if work_dir is not None else directory
        manifest, _ = adapter.writer(
            root,
            self.sources(plan),
            storage=self.owner.storage,
            modalities=plan.modalities,
            checkpoint=checkpoint,
            **({"work_dir": effective_work_dir} if "work_dir" in writer_params else {}),
            **({"hash_files": False} if skip_writer_hash else {}),
            **({"processor_version": plan.processor_version} if adapter.homogeneous else {}),
            **(
                {"merge_gripper_into_action": bool(plan.merge_gripper_into_action)}
                if getattr(plan, "merge_gripper_into_action", None) is not None
                and "merge_gripper_into_action" in inspect.signature(adapter.writer).parameters
                else {}
            ),
            **(
                {"include_waist": bool(plan.include_waist)}
                if getattr(plan, "include_waist", None) is not None
                and "include_waist" in inspect.signature(adapter.writer).parameters
                else {}
            ),
            **(
                {"val_split_ratio": float(plan.val_split_ratio)}
                if getattr(plan, "val_split_ratio", None) is not None
                and "val_split_ratio" in inspect.signature(adapter.writer).parameters
                else {}
            ),
        )
        prefix = "" if adapter.standalone_dataset else "collection/"
        extra = {} if omit_manifest else {
            "collection/hc/collection_manifest.json": canonical(manifest),
            "delivery.json": inventory_document(plan),
        }
        records = {m.data.data_version_id: m.collection_record for m in plan.members if m.collection_record}
        if records and not omit_records:
            extra["collection_records.json"] = record_document(records)
        inventory = [
            (
                prefix + entry["path"],
                entry["size"],
                None if (private_files or omit_manifest) else entry.get("sha256"),
                root / entry["path"],
            )
            for entry in manifest["files"]
        ] + [
            (name, len(body), hashlib.sha256(body).hexdigest(), body)
            for name, body in extra.items()
        ]
        self.owner.repository.pin_totals(row, len(inventory), sum(item[1] for item in inventory))
        self.owner.repository.phase(row, "archiving")
        count = size = 0
        last_report = time.monotonic()
        with zipfile.ZipFile(
            archive_path, "w", compression=zipfile.ZIP_STORED, allowZip64=True
        ) as archive:
            if mcap_payload:
                # Bundle readers identify this layout without adding a delivery.json file.
                archive.comment = plan.archive_format.encode("ascii")
            for name, expected_size, expected_hash, origin in sorted(inventory):
                entry = zipfile.ZipInfo(name, (1980, 1, 1, 0, 0, 0))
                entry.external_attr = 0o100644 << 16
                checksum = hashlib.sha256() if expected_hash is not None else None
                read_size = 0
                with (
                    (
                        io.BytesIO(origin) if isinstance(origin, bytes) else origin.open("rb")
                    ) as source,
                    archive.open(entry, "w", force_zip64=True) as output,
                ):
                    for block in iter(lambda: source.read(1024**2), b""):
                        checkpoint()
                        read_size += len(block)
                        if read_size > expected_size:
                            raise PackageConflict("collection member exceeds frozen size")
                        if checksum is not None:
                            checksum.update(block)
                        output.write(block)
                        size += len(block)
                        if time.monotonic() - last_report >= 1:
                            self.owner.repository.progress(row, count, size)
                            last_report = time.monotonic()
                if read_size != expected_size or (checksum is not None and checksum.hexdigest() != expected_hash):
                    raise PackageConflict("collection member differs from frozen inventory")
                if not isinstance(origin, bytes):
                    # Halve peak scratch disk usage once bytes are safely verified in delivery.zip.
                    origin.unlink(missing_ok=True)
                count += 1
                self.owner.repository.progress(row, count, size)
        if cache_receipt and file_names is None:
            # The local cache hashes its publication stream and returns the receipt.
            return None, archive_path.stat().st_size
        from .export_workspace import hash_file_with_checkpoint

        digest_hex = hash_file_with_checkpoint(archive_path, checkpoint)
        if file_names is not None:
            from .export_file_names import collection_files

            file_names.extend(collection_files(manifest, plan))
        return digest_hex, archive_path.stat().st_size

    def prebuild_shard(self, plan, work_dir, start_index: int, end_index: int, checkpoint=lambda: None) -> int:
        from .export_formats import from_archive

        total = len(plan.members)
        lo = max(0, int(start_index))
        hi = min(total, int(end_index))
        if lo >= hi:
            return 0
        selections = self.sources(plan)
        indices = list(range(lo, hi))
        adapter = from_archive(plan.archive_format)
        writer_fn = adapter.writer
        target = getattr(writer_fn, "func", writer_fn)
        kw = dict(getattr(writer_fn, "keywords", None) or {})
        name = getattr(target, "__name__", "")

        if name == "mcap":
            from .normalized_export import prebuild_mcap_episodes

            prebuild_mcap_episodes(
                selections,
                indices,
                storage=self.owner.storage,
                work_dir=work_dir,
                checkpoint=checkpoint,
                compact_invalid=True,
                split_annotations=kw.get("split_annotations", True),
                committed_rows=kw.get("committed_rows", False),
                upload_names=kw.get("upload_names", False),
                legacy_sync=kw.get("legacy_sync", True),
                fast_png=kw.get("fast_png", False),
                hash_files=False if plan.archive_format in {"mcap_collection_zip/9", "mcap_collection_zip/10", "mcap_collection_zip/11", "mcap_collection_zip/12", "mcap_collection_zip/13", "mcap_collection_zip/14", "mcap_collection_zip/15", "mcap_collection_zip/16"} else kw.get("hash_files", True),
                aligned_x1=kw.get("aligned_x1", False),
                normalize_legacy_x1=kw.get("normalize_legacy_x1", False),
            )
            return len(indices)
        if name == "legacy_selected_mcap":
            from .normalized_export import prebuild_mcap_episodes

            prebuild_mcap_episodes(
                selections,
                indices,
                storage=self.owner.storage,
                work_dir=work_dir,
                checkpoint=checkpoint,
                compact_invalid=False,
                split_annotations=False,
                legacy_sync=True,
            )
            return len(indices)
        if name == "original":
            from .original_export import prebuild_original_episodes

            prebuild_original_episodes(
                selections, indices, storage=self.owner.storage, work_dir=work_dir, checkpoint=checkpoint
            )
            return len(indices)
        if name == "legacy_mcap":
            from .original_export import prebuild_legacy_mcap_episodes

            prebuild_legacy_mcap_episodes(
                selections, indices, storage=self.owner.storage, work_dir=work_dir, checkpoint=checkpoint
            )
            return len(indices)
        if name == "holobrain":
            from .export_holobrain_cache import prebuild_holobrain_episodes

            prebuild_holobrain_episodes(
                selections,
                indices,
                storage=self.owner.storage,
                work_dir=work_dir,
                checkpoint=checkpoint,
                compact_invalid=True,
                split_annotations=kw.get("split_annotations", True),
                use_committed_actions=kw.get("use_committed_actions", False),
            )
            return len(indices)
        if name in {"training_lerobot", "clean_lerobot", "lerobot"}:
            from .export_lerobot_cache import prebuild_lerobot_episodes

            prebuild_lerobot_episodes(
                selections,
                indices,
                storage=self.owner.storage,
                work_dir=work_dir,
                modalities=plan.modalities,
                processor_version=plan.processor_version,
                clean_dataset=name in {"training_lerobot", "clean_lerobot"},
                checkpoint=checkpoint,
            )
            return len(indices)
        return 0
