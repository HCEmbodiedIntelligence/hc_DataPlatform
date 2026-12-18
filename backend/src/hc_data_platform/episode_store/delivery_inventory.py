"""Frozen delivery inventory and ZIP64 package writer, independent of delivery services."""

import hashlib
import io
import time
import zipfile
from contextlib import nullcontext

from .collection_delivery_models import CollectionDeliveryPlan
from .collection_records import record_document
from .errors import PackageConflict
from .models import canonical
from .processed_archive import processed_archive


def inventory_document(plan):
    return canonical(
        {
            "format": "hc-episode-delivery/1",
            "job_id": plan.job_id,
            "plan": plan.model_dump(mode="json"),
            "is_reassembled_collection": isinstance(plan, CollectionDeliveryPlan),
            "model_depth_training_support": "NOT_VALIDATED",
        }
    )


def archive_packages(
    packages, plan, destination, checkpoint, progress, *, pin_totals=lambda *_: None
):
    """Write deterministic ZIP64 using fixed inventory and bounded read buffers."""
    # shortcut: duplicated from delivery.py:44 while delivery.py is frozen;
    # replace copy in delivery.py with an import once concurrent work commits.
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
            prepared = (
                nullcontext((package, False))
                if plan.processor_version == "hc-episode-archive/1"
                else processed_archive(package, destination.parent, checkpoint)
            )
            with prepared as (view, derived):
                for entry in view.manifest.files:
                    with view.file(entry.path) as path, path.open("rb") as stream:
                        member(
                            archive,
                            f"{selection.root}/{entry.path}",
                            stream,
                            entry.size,
                            entry.sha256,
                        )
                documents = [("hc/manifest.json", view.manifest)]
                if not derived:
                    documents.append(("hc/commit.json", package.receipt))
                for name, document in documents:
                    body = canonical(document.model_dump(mode="json"))
                    member(
                        archive,
                        f"{selection.root}/{name}",
                        io.BytesIO(body),
                        len(body),
                        hashlib.sha256(body).hexdigest(),
                    )
        records = {
            m.data.data_version_id: m.collection_record
            for m in plan.members
            if m.collection_record
        }
        if records:
            body = record_document(records)
            member(
                archive,
                "collection_records.json",
                io.BytesIO(body),
                len(body),
                hashlib.sha256(body).hexdigest(),
            )
        body = inventory_document(plan)
        member(
            archive, "delivery.json", io.BytesIO(body), len(body), hashlib.sha256(body).hexdigest()
        )
    pin_totals(count, size)
    checksum = hashlib.sha256()
    with destination.open("rb") as stream:
        for block in iter(lambda: stream.read(1024**2), b""):
            checkpoint()
            checksum.update(block)
    return checksum.hexdigest(), destination.stat().st_size
