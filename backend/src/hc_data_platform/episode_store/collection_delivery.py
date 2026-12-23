"""Collection freezing/archiving on the existing scoped Episode delivery outbox."""

import hashlib
import inspect
import io
import time
import zipfile

from hc_data_platform.annotation.delivery_models import RequestAnnotationDelivery
from hc_data_platform.security import AuthContext

from .collection_delivery_models import (
    ApprovedExclusionSpan,
    CollectionDeliveryMember,
    CollectionDeliveryPlan,
)
from .collection_export import (
    CollectionSource,
    contract,
    preflight,
    selected_info,
)
from .collection_records import episode_records, record_document
from .delivery_inventory import inventory_document
from .delivery_repository import failure, scope_key
from .errors import PackageConflict
from .models import canonical, digest


def _resolve_robot_types(repository, organization_id: str, robot_ids: set[str]) -> dict[str, str]:
    ids = sorted(rid for rid in robot_ids if isinstance(rid, str) and rid and rid != "unknown")
    if not ids or repository is None:
        return {}
    tx = getattr(repository, "transaction", None)
    if not callable(tx):
        return {}
    cm = tx()
    if not hasattr(cm, "__enter__") or not hasattr(cm, "__exit__"):
        return {}
    with cm as cursor:
        cursor.execute(
            """
            SELECT r.robot_id,
                   COALESCE(
                       NULLIF(CASE WHEN BTRIM(m.model_code) ~ '^[0-9]+$' THEN '' ELSE BTRIM(m.model_code) END, ''),
                       NULLIF(BTRIM(m.display_name), ''),
                       NULLIF(BTRIM(r.display_name), ''),
                       NULLIF(BTRIM(h.snapshot->>'display_name'), '')
                   ) AS robot_type
            FROM robotics.robot_assets r
            LEFT JOIN registry.robot_model_versions v
              ON v.organization_id = r.organization_id AND v.version_id = r.robot_model_version_id
            LEFT JOIN registry.robot_models m
              ON m.organization_id = v.organization_id AND m.model_id = v.robot_model_id
            LEFT JOIN robotics.robot_history_anchors h
              ON h.organization_id = r.organization_id AND h.robot_id = r.robot_id
            WHERE r.organization_id = %s AND r.robot_id = ANY(%s)
            """,
            (organization_id, ids),
        )
        rows = cursor.fetchall()
    if not isinstance(rows, (list, tuple)):
        return {}
    return {
        robot_id: robot_type.strip()
        for row in rows
        if isinstance(row, (list, tuple)) and len(row) == 2
        for robot_id, robot_type in (row,)
        if isinstance(robot_id, str) and isinstance(robot_type, str) and robot_type.strip()
    }


def _resolve_approved_exclusions(
    repository,
    scope: tuple[str, str, str],
    data_refs,
) -> dict[str, tuple[ApprovedExclusionSpan, ...]]:
    """Resolve effective exclusions from latest approved annotation tasks in one query."""
    refs_by_version = {ref.data_version_id: ref for ref in data_refs}
    if not refs_by_version or repository is None:
        return {}
    tx = getattr(repository, "transaction", None)
    if not callable(tx):
        return {}
    cm = tx()
    if not hasattr(cm, "__enter__") or not hasattr(cm, "__exit__"):
        return {}
    from hc_data_platform.annotation.internal.errors import _add_interval, _subtract_interval

    with cm as cursor:
        cursor.execute(
            """
            SELECT t.task_id, t.data_ref, o.kind, o.start_step, o.end_step
            FROM annotation.annotation_tasks t
            JOIN annotation.annotation_operations o
              ON o.task_id = t.task_id AND o.revision <= t.approved_revision
            WHERE t.organization_id = %s AND t.project_id = %s AND t.region_code = %s
              AND t.data_ref->>'data_version_id' = ANY(%s)
              AND t.status = 'APPROVED'
              AND t.approved_revision = t.current_revision
              AND t.approved_review_id IS NOT NULL
            ORDER BY t.updated_at DESC, t.task_id, o.revision ASC, o.operation_sequence ASC
            """,
            (*scope, list(refs_by_version)),
        )
        rows = cursor.fetchall()
    if not isinstance(rows, (list, tuple)) or not rows:
        return {}

    chosen_task: dict[str, str] = {}
    intervals_by_version: dict[str, list[tuple[int, int]]] = {}
    for row in rows:
        if not isinstance(row, (list, tuple)) or len(row) != 5:
            continue
        task_id, data_ref_doc, kind, start_step, end_step = row
        if not isinstance(data_ref_doc, dict):
            continue
        version_id = data_ref_doc.get("data_version_id")
        if version_id not in refs_by_version:
            continue
        expected = refs_by_version[version_id].model_dump(mode="json")
        if data_ref_doc != expected:
            continue
        task_key = str(task_id)
        if version_id not in chosen_task:
            chosen_task[version_id] = task_key
        elif chosen_task[version_id] != task_key:
            continue
        current = intervals_by_version.get(version_id, [])
        start_i, end_i = int(start_step), int(end_step)
        if str(kind) == "EXCLUDE":
            current = _add_interval(current, start_i, end_i)
        else:
            current = _subtract_interval(current, start_i, end_i)
        intervals_by_version[version_id] = current

    return {
        version_id: tuple(
            ApprovedExclusionSpan(start_step=start, end_step=end)
            for start, end in intervals
            if start < end
        )
        for version_id, intervals in intervals_by_version.items()
        if intervals
    }


class CollectionDelivery:
    def __init__(self, owner):
        self.owner = owner

    def authorize(self, plan, auth, *, metadata_only=False):
        for member in plan.members:
            if member.annotation is not None:
                if self.owner.annotations is None:
                    raise failure(
                        "ANNOTATIONS_UNAVAILABLE", "Annotation delivery is not configured.", 503
                    )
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
        for selected in sorted(body.members, key=lambda m: m.data.data_version_id):
            data = selected.data
            if data.identity.scope != scope_key():
                raise PermissionError("collection selection differs from authorized scope")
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
                task = self.owner.annotations.authorize(selected.annotation.task_id, auth)
                if task.data_ref != data:
                    raise PackageConflict("selected annotation is bound to different data")
                if task.current_revision != selected.annotation.revision:
                    raise failure(
                        "ANNOTATION_CHANGED", "当前标注已更新，请刷新后重新确认导出。", 409
                    )
                selection = self.owner.annotations.freeze_selection(
                    selected.annotation.task_id,
                    RequestAnnotationDelivery(
                        **selected.annotation.model_dump(exclude={"task_id"})
                    ),
                    auth,
                )
                annotation = selection.plan
            sel_tuple = selected_info(package, modalities)
            preselected[id(package)] = sel_tuple
            _, depth, _ = sel_tuple
            evidence = package.document("hc/modalities.json")["depth"]
            profiles = {
                feature: package.document(evidence[feature]["evidence_path"] + "/profile.json")[
                    "profile_sha256"
                ]
                for feature in depth
                if modalities == "rgbd"
            }
            members.append(
                CollectionDeliveryMember(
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
            )
            sources.append(CollectionSource(package))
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
        result, preselected = [], {}
        for member in plan.members:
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
            preselected[id(package)] = sel_tuple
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
            result.append(
                CollectionSource(
                    package,
                    annotation,
                    track,
                    review,
                    member.camera_calibration,
                    approved_exclusions=tuple(
                        (span.start_step, span.end_step) for span in member.approved_exclusions
                    ),
                )
            )
        robot_types = _resolve_robot_types(
            getattr(self.owner, "repository", None),
            organization,
            {s.package.manifest.input.robot_id for s in result},
        )
        if robot_types:
            result = [
                CollectionSource(
                    s.package,
                    s.annotation_file,
                    s.track,
                    s.review_document,
                    s.camera_calibration,
                    robot_type=robot_types.get(s.package.manifest.input.robot_id),
                    approved_exclusions=s.approved_exclusions,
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

    def build(self, plan, directory, archive_path, row, checkpoint, *, file_names=None, cache_receipt=False):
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
        manifest, _ = adapter.writer(
            root,
            self.sources(plan),
            storage=self.owner.storage,
            modalities=plan.modalities,
            checkpoint=checkpoint,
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
                count += 1
                self.owner.repository.progress(row, count, size)
        if cache_receipt and file_names is None:
            # The local cache hashes its publication stream and returns the receipt.
            return None, archive_path.stat().st_size
        checksum = hashlib.sha256()
        with archive_path.open("rb") as source:
            for block in iter(lambda: source.read(1024**2), b""):
                checkpoint()
                checksum.update(block)
        if file_names is not None:
            from .export_file_names import collection_files

            file_names.extend(collection_files(manifest, plan))
        return checksum.hexdigest(), archive_path.stat().st_size
