"""Worker-only QC, sensor alignment, and commit adapters for soft Episodes."""

from __future__ import annotations

import json
import logging
import math
import subprocess
import tempfile
from collections.abc import Callable, Iterator, Mapping
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager, suppress
from contextvars import copy_context
from datetime import datetime, timedelta, timezone
from fractions import Fraction
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from pydantic import ValidationError

from hc_data_platform.aligned_media.ports import AlignedMediaRepositoryPort
from hc_data_platform.alignment.ports import AlignmentPort
from hc_data_platform.core.errors import ProblemException
from hc_data_platform.core.ingest_timing import dataset_episode_id, episode_stage, span, timed
from hc_data_platform.core.structured_logging import log_event
from hc_data_platform.lance_catalog.ports import LanceCatalogPort
from hc_data_platform.object_storage.artifacts import ArtifactWorkspace
from hc_data_platform.object_storage.ports import ObjectStoragePort
from hc_data_platform.quality.evidence import QcEvaluation
from hc_data_platform.quality.models import (
    QualityInputV1,
    QualityStatus,
    QualityStreamObservationV1,
)
from hc_data_platform.quality.ports import QualityEvaluationPort
from hc_data_platform.security.audit import canonical_hash
from hc_data_platform.verification.ports import DecoderProbe
from hc_data_platform.workflow.models import (
    ContinuousEpisodeQcActivityOutput,
    ContinuousEpisodeStateActivityInput,
    ContinuousEpisodeStateActivityOutput,
    ContinuousEpisodeWorkflowInput,
)

from .asset_models import (
    RecordingAssetRole,
    RecordingConfigurationV1,
)
from .models import RecordingScope
from .pipeline.alignment_commit import _EpisodeAlignmentCommitMixin
from .pipeline.helpers import (
    _MAX_SENSOR_MESSAGES,
    _assets_for_role,
    _datetime_ns,
    _episode_messages,
    _episode_sensor_timestamp,
    _looks_like_jpeg_message,
    _only_role,
    _rate_matches,
    matching_recording_report,
    scan_fingerprint,
)
from .pipeline.helpers import (
    CatalogFragmentAdapterPort as CatalogFragmentAdapterPort,
)
from .pipeline.helpers import (
    ContinuousDatasetProjectionPort as ContinuousDatasetProjectionPort,
)
from .pipeline.helpers import (
    ContinuousEpisodeProcessingError as ContinuousEpisodeProcessingError,
)
from .pipeline.helpers import (
    ContinuousEpisodeVersionConflict as ContinuousEpisodeVersionConflict,
)
from .pipeline.helpers import (
    FragmentWriterFactoryPort as FragmentWriterFactoryPort,
)
from .pipeline.resolver import (
    PostgresContinuousEpisodeManifestDiscovery as PostgresContinuousEpisodeManifestDiscovery,
)
from .pipeline.resolver import (
    PostgresContinuousEpisodeWorkflowInputResolver as PostgresContinuousEpisodeWorkflowInputResolver,
)
from .repository import ContinuousRecordingRepository


class ContinuousEpisodeProcessingService(_EpisodeAlignmentCommitMixin):
    def __init__(
        self,
        *,
        connection_factory: Callable[[], Any],
        repository: ContinuousRecordingRepository,
        storage: ObjectStoragePort,
        decoder: DecoderProbe,
        quality: QualityEvaluationPort,
        alignment: AlignmentPort,
        fragment_writers: FragmentWriterFactoryPort,
        staging: ArtifactWorkspace,
        staging_ttl: timedelta,
        catalog_fragments: CatalogFragmentAdapterPort,
        catalog: LanceCatalogPort,
        media_repository: AlignedMediaRepositoryPort,
        dataset_projection: ContinuousDatasetProjectionPort,
        ffmpeg_binary: str = "ffmpeg",
        ffprobe_binary: str = "ffprobe",
        process_timeout_seconds: float = 3_600,
        episode_packages: Any = None,
        robot_scenes: Any = None,
    ) -> None:
        self._connection_factory = connection_factory
        self._repository = repository
        self._storage = storage
        self._decoder = decoder
        self._quality = quality
        self._alignment = alignment
        self._fragment_writers = fragment_writers
        self._staging = staging
        self._staging_ttl = staging_ttl
        self._catalog_fragments = catalog_fragments
        self._catalog = catalog
        self._media_repository = media_repository
        self._dataset_projection = dataset_projection
        self._ffmpeg = ffmpeg_binary
        self._ffprobe = ffprobe_binary
        self._timeout = process_timeout_seconds
        self._episode_packages = episode_packages
        self._robot_scenes = robot_scenes

    def update_state(
        self, request: ContinuousEpisodeStateActivityInput
    ) -> ContinuousEpisodeStateActivityOutput:
        scope = RecordingScope(
            organization_id=request.organization_id,
            project_id=request.project_id,
            region_code=request.region_code,
        )
        current = self._repository.get_episode_processing(
            scope, request.recording_id, request.episode_id
        )
        if current is None:
            raise ContinuousEpisodeProcessingError("continuous Episode ledger is missing")
        if (
            request.expected_workflow_id is not None
            and request.expected_workflow_id != current.workflow_id
        ) or (request.expected_workflow_id is None and ":retry:" in (current.workflow_id or "")):
            raise ContinuousEpisodeProcessingError("stale Episode processing attempt")
        updates = {
            "status": request.new_status,
            "qc_report_id": request.qc_report_id or current.qc_report_id,
            "alignment_attempt_id": request.alignment_attempt_id or current.alignment_attempt_id,
            "dataset_id": request.dataset_id,
            "dataset_episode_id": request.dataset_episode_id,
            "dataset_version": request.dataset_version,
            "lance_version": request.lance_version,
            "data_ref": request.data_ref,
            "collection_version_id": request.collection_version_id,
            "annotation_task_id": request.annotation_task_id,
            "aligned_media_camera_count": request.aligned_media_camera_count,
            "failure_code": request.failure_code,
            "failure_stage": request.failure_stage,
            "updated_at": datetime.now(timezone.utc),
        }
        desired = type(current).model_validate({**current.model_dump(), **updates})
        if current.status is request.new_status:
            comparable = desired.model_copy(update={"updated_at": current.updated_at})
            if comparable != current:
                raise ContinuousEpisodeProcessingError(
                    "idempotent Episode state replay disagrees with persisted evidence"
                )
            self._settle_version_reservation(current)
            return ContinuousEpisodeStateActivityOutput(episode=current)
        if current.status is not request.expected_status:
            raise ContinuousEpisodeProcessingError(
                f"Episode state is {current.status.value}, expected {request.expected_status.value}"
            )
        try:
            persisted = self._repository.save_episode_processing(
                desired, expected_status=request.expected_status
            )
        except ProblemException as exc:
            if exc.problem.code != "EPISODE_PROCESSING_STATUS_CONFLICT":
                raise
            persisted = self._repository.get_episode_processing(
                scope, request.recording_id, request.episode_id
            )
            if (
                persisted is None
                or desired.model_copy(update={"updated_at": persisted.updated_at}) != persisted
            ):
                raise
        self._settle_version_reservation(persisted)
        return ContinuousEpisodeStateActivityOutput(episode=persisted)

    @episode_stage("QUALITY_SCAN", lambda self, request, **_: dataset_episode_id(request.projection.rollout_id))
    def inspect_quality(self, request: ContinuousEpisodeWorkflowInput, *, recording_quality=False):
        findings: set[str] = set()
        sensor_count = 0
        capture_quality = None
        warning_codes = set()
        preserved_clock = (
            request.storage_format == "lerobot_v3"
            and bool(request.recording_config.cameras)
            and request.recording_config.recorder_version
            in {"native-mcap-recording/3", "native-mcap-recording/4"}
        )
        raw_timing = raw_evidence = None
        with ExitStack() as contexts:
            extra = ("source/frames.jsonl",) if preserved_clock else ()
            assets = {asset.relative_path: asset for asset in request.assets}
            localized = contexts.enter_context(self._localized_assets(
                request, roles={RecordingAssetRole.RAW_VIDEO, RecordingAssetRole.SENSOR_DATA,
                                RecordingAssetRole.RECORDING_CONFIG},
                extra_paths=extra + (("mcap-provenance.json",) if request.capture_snapshot else ())))
            if request.capture_snapshot and "mcap-provenance.json" in assets:
                provenance = json.loads(localized[assets["mcap-provenance.json"].asset_id].read_bytes())
                if provenance.get("motion_capture"):
                    from hc_data_platform.lerobot_imports.mcap_original import ORIGINAL_PATH

                    from .replay.motion_timing import RawTaskTiming
                    original = assets[ORIGINAL_PATH]
                    if original.content_sha256 != provenance["motion_capture"]["raw_sha256"]:
                        raise ValueError("MCAP_MOTION_SOURCE_HASH_MISMATCH")
                    originals = contexts.enter_context(self._localized_assets(
                        request, roles=set(), extra_paths=(ORIGINAL_PATH,)))
                    origin = provenance["source_origin_ns"]
                    bounds = (None, None) if recording_quality else (
                        origin + request.start_offset_ns, origin + request.end_offset_ns)
                    raw_timing = RawTaskTiming(originals[original.asset_id], request.capture_snapshot, *bounds, numeric=True)
                    raw_evidence = raw_timing.report()
                    raw_evidence["source_sha256"] = original.content_sha256
                    raw_evidence["max_published_change_by_axis"] = raw_timing.largest_action_jumps
                    if raw_evidence["axis_issues"]:
                        findings.add("HC_TASK_RAW_JOINT_COVERAGE")
                    # The generic vector comparator only sees adjacent messages.
                    # Interleaved hands can separate consecutive writes on one axis.
                    enabled = request.quality_profile.enabled_codes
                    if enabled is None or "QC_ACTION_JUMP" in enabled:
                        peak = max(raw_timing.largest_action_jumps.values(), default=0.)
                        limits = request.quality_profile.action
                        if limits.maximum_jump_reject is not None and peak > limits.maximum_jump_reject:
                            findings.add("QC_ACTION_JUMP")
                        elif limits.maximum_jump_risk is not None and peak > limits.maximum_jump_risk:
                            warning_codes.add("QC_ACTION_JUMP")
            preserved = None
            if preserved_clock:
                from .package import preserved_frames

                trace_paths = {
                    a.relative_path: localized[a.asset_id]
                    for a in request.assets if a.relative_path == "source/frames.jsonl"
                }
                try:
                    preserved = preserved_frames(request, trace_paths)
                except (KeyError, ValueError, TypeError):
                    findings.add("VIDEO_EPISODE_WINDOW_MISSING")
                    preserved = []

            config_asset = _only_role(request.assets, RecordingAssetRole.RECORDING_CONFIG)
            try:
                raw_config = json.loads(localized[config_asset.asset_id].read_bytes())
                persisted_config = RecordingConfigurationV1.model_validate(raw_config)
            except (OSError, KeyError, UnicodeDecodeError, ValueError, TypeError, ValidationError):
                persisted_config = None
                findings.add("RECORDING_CONFIG_INVALID")
            if persisted_config != request.recording_config:
                findings.add("RECORDING_CONFIG_MISMATCH")
            if any(
                camera.clock_domain != request.recording_config.primary_clock_domain
                for camera in request.recording_config.cameras
            ) or any(
                sensor.clock_domain != request.recording_config.primary_clock_domain
                for sensor in request.recording_config.sensors
            ):
                findings.add("CLOCK_DOMAIN_MISMATCH")

            if (
                request.recording_config.recorder_version
                in {"openarm-session/v2", "native-mcap-recording/1", "native-mcap-recording/2", "native-mcap-recording/3", "native-mcap-recording/4"}
                and request.storage_format == "lerobot_v3"
            ):
                from .action_labels import window_config
                from .capture_quality import summarize

                capture_quality = summarize(
                    [
                        localized[a.asset_id]
                        for a in _assets_for_role(request.assets, RecordingAssetRole.SENSOR_DATA)
                    ],
                    request.start_offset_ns,
                    request.end_offset_ns,
                    request.quality_profile,
                    output=(request.capture_snapshot or {}).get("output"),
                    check_action_gaps=request.recording_config.recorder_version.startswith("native-mcap-recording/"),
                    label_config=window_config(request.capture_snapshot, request.capture_validation),
                )
                findings.update(capture_quality["reject_codes"])
                warning_codes.update(capture_quality["warning_codes"])

            config_by_camera = {
                camera.camera_id: camera for camera in request.recording_config.cameras
            }
            sensor_counter = [0]

            def quality_observations() -> Iterator[QualityStreamObservationV1]:
                for asset in _assets_for_role(request.assets, RecordingAssetRole.SENSOR_DATA):
                    observations = self._sensor_quality_observations(
                        localized[asset.asset_id],
                        request,
                        findings=findings,
                        counter=sensor_counter,
                        tolerate_declared_gaps=capture_quality is not None,
                    )
                    for observation in observations:
                        if raw_timing and observation.topic in (request.quality_profile.joint_topic,
                                                                request.quality_profile.action.topic):
                            continue
                        yield observation
                if raw_timing:
                    yield from raw_timing.observations(request.quality_profile,
                        _datetime_ns(request.projection.started_at), _datetime_ns(request.projection.ended_at))
                video_assets = _assets_for_role(request.assets, RecordingAssetRole.RAW_VIDEO)
                if len(video_assets) <= 1:
                    for asset in video_assets:
                        camera = config_by_camera.get(asset.camera_id or "")
                        if camera is None:
                            findings.add("VIDEO_CAMERA_MISSING_FROM_CONFIG")
                            continue
                        yield from self._video_quality_observations(
                            localized[asset.asset_id],
                            request=request,
                            camera=camera,
                            findings=findings,
                            preserved=preserved,
                        )
                else:
                    def _inspect_asset(asset, camera):
                        local_findings: set[str] = set()
                        obs = list(
                            self._video_quality_observations(
                                localized[asset.asset_id],
                                request=request,
                                camera=camera,
                                findings=local_findings,
                                preserved=preserved,
                            )
                        )
                        return obs, local_findings

                    tasks = []
                    with ThreadPoolExecutor(
                        max_workers=min(6, len(video_assets)),
                        thread_name_prefix="qc-video",
                    ) as pool:
                        for asset in video_assets:
                            camera = config_by_camera.get(asset.camera_id or "")
                            if camera is None:
                                tasks.append((None, None))
                            else:
                                tasks.append((camera, pool.submit(copy_context().run, _inspect_asset, asset, camera)))
                        for camera, future in tasks:
                            if camera is None:
                                findings.add("VIDEO_CAMERA_MISSING_FROM_CONFIG")
                                continue
                            obs, local_findings = future.result()
                            findings.update(local_findings)
                            yield from obs

            if raw_timing:
                joints, actions = raw_timing.numeric(_datetime_ns(request.projection.started_at),
                                                    _datetime_ns(request.projection.ended_at))
            else:
                joints, actions = self._openarm_numeric_quality(request, localized, findings, capture_quality)
            from .capture_quality import alignment_offsets

            measured_offsets = alignment_offsets(
                [localized[a.asset_id] for a in _assets_for_role(request.assets, RecordingAssetRole.SENSOR_DATA)],
                request.start_offset_ns, request.end_offset_ns,
                label_config=window_config(request.capture_snapshot, request.capture_validation),
            ) if capture_quality is not None else {}
            if raw_timing:
                measured_offsets = raw_timing.offsets
            quality_data = QualityInputV1(
                rollout_id=request.projection.rollout_id,
                source_sha256=request.projection.source_sha256,
                start_ns=_datetime_ns(request.projection.started_at),
                end_ns=_datetime_ns(request.projection.ended_at),
                topic_timestamps_ns={},
                image_checks_applicable=request.recording_config.collection_mode != "JOINT_ONLY",
                joints=joints,
                actions=actions,
                modality_offsets_ns=measured_offsets,
                complete_step_ratio=capture_quality["valid_ratio"] if capture_quality else 1.0,
            )
            rule_evidence = None
            if request.storage_format == "lerobot_v3":
                evaluation = self._quality.evaluate_with_evidence(
                    quality_data, request.quality_profile, observations=quality_observations()
                )
                report, rule_evidence = evaluation.report, evaluation.evidence
                if not recording_quality:
                    if self._episode_packages is None:
                        raise ContinuousEpisodeProcessingError(
                            "Episode package service is required"
                        )
                    self._episode_packages.quality_evidence.put(evaluation)
            else:
                report = self._quality.evaluate_stream(
                    quality_data, quality_observations(), request.quality_profile
                )
            sensor_count = sensor_counter[0]
            if report.status is QualityStatus.REJECT:
                findings.add(f"QUALITY_{report.status.value}")
            elif report.status is not QualityStatus.PASS:
                warning_codes.add(f"QUALITY_{report.status.value}")

        status = "PASS" if not findings else "REJECT"
        report_document = {
            "schema_version": (
                "continuous-recording-qc/v1" if recording_quality else "continuous-episode-qc/v1"
            ),
            "recording_id": request.projection.recording_id,
            "episode_id": request.projection.episode_id,
            "rollout_id": request.projection.rollout_id,
            "source_sha256": request.projection.source_sha256,
            "status": status,
            "finding_codes": sorted(findings),
            "video_count": len(_assets_for_role(request.assets, RecordingAssetRole.RAW_VIDEO)),
            "sensor_message_count": sensor_count,
            "warning_codes": sorted(warning_codes),
            **({"capture_quality": capture_quality} if capture_quality is not None else {}),
            **({"raw_task_sources": raw_evidence, "sensor_message_count_scope": "derived recording channels"}
               if raw_evidence is not None else {}),
            "quality_report": report.model_dump(mode="json"),
            **({"rule_evidence": rule_evidence.model_dump(mode="json")} if rule_evidence else {}),
        }
        if recording_quality and rule_evidence is not None and status == "PASS":
            report_document["scan_fingerprint"] = scan_fingerprint(request)
        return report_document

    def _reuse_recording_quality(self, request):
        if self._episode_packages is None:
            return None
        document = matching_recording_report(request, self._connection_factory)
        if document is None:
            return None
        source = request.projection
        previous = QcEvaluation.model_validate(
            {
                "report": document["quality_report"],
                "evidence": document["rule_evidence"],
            }
        )
        evaluation = self._quality.reuse_evaluation(
            previous,
            rollout_id=source.rollout_id,
            source_sha256=source.source_sha256,
            profile=request.quality_profile,
        )
        if evaluation is None:
            return None
        self._episode_packages.quality_evidence.put(evaluation)
        log_event(logging.getLogger(__name__), logging.INFO, "QUALITY.RECORDING_REPORT_REUSED")
        return {
            **{key: value for key, value in document.items() if key != "scan_fingerprint"},
            "schema_version": "continuous-episode-qc/v1",
            "episode_id": source.episode_id,
            "rollout_id": source.rollout_id,
            "source_sha256": source.source_sha256,
            "quality_report": evaluation.report.model_dump(mode="json"),
            "rule_evidence": evaluation.evidence.model_dump(mode="json"),
        }

    @episode_stage("EPISODE_QC", lambda self, request, **_: dataset_episode_id(request.projection.rollout_id))
    def qc(self, request: ContinuousEpisodeWorkflowInput) -> ContinuousEpisodeQcActivityOutput:
        report_document = self._reuse_recording_quality(request) or self.inspect_quality(request)
        status = report_document["status"]
        report_sha = canonical_hash(report_document)
        report_id = f"crqc_{report_sha[:32]}"
        self._put_qc_report(request, report_id, report_sha, status, report_document)
        return ContinuousEpisodeQcActivityOutput(
            report_id=report_id,
            status=status,
            finding_codes=tuple(report_document["finding_codes"]),
            inspected_video_count=len(
                _assets_for_role(request.assets, RecordingAssetRole.RAW_VIDEO)
            ),
            inspected_sensor_message_count=report_document["sensor_message_count"],
        )


    @contextmanager
    def _localized_assets(
        self,
        request: ContinuousEpisodeWorkflowInput,
        *,
        roles: set[RecordingAssetRole],
        extra_paths: tuple[str, ...] = (),
    ) -> Iterator[dict[str, Path]]:
        selected = tuple(
            item for item in request.assets if item.role in roles or item.relative_path in extra_paths
        )
        with tempfile.TemporaryDirectory(prefix="continuous-episode-") as raw_directory:
            root = Path(raw_directory)
            localized: dict[str, Path] = {}
            from .derived_cache import DerivedCache

            source = request.projection
            derived = DerivedCache(
                self._storage,
                self._connection_factory,
                (source.organization_id, source.project_id, source.region_code),
                root,
            )
            for asset in selected:
                suffix = Path(urlparse(asset.object_key).path).suffix or ".raw"
                localized[asset.asset_id] = derived.localize(
                    asset.object_key,
                    asset.relative_path,
                    asset.size_bytes,
                    asset.content_sha256,
                    root / f"{asset.asset_id}{suffix}",
                )
            yield localized

    def _openarm_numeric_quality(self, request, localized, findings, capture_quality=None):
        """Evaluate the actual recorded vectors as well as MCAP timing and video."""
        from hc_data_platform.quality.models import ActionObservation, JointObservation

        if request.recording_config.recorder_version not in {
            "openarm-session/v2",
            "native-mcap-recording/1",
            "native-mcap-recording/2",
            "native-mcap-recording/3",
            "native-mcap-recording/4",
        }:
            return (), ()
        configured = {s.topic: s for s in request.recording_config.sensors}
        joints, actions = [], []
        layouts = {}
        # The report keeps the sorted list; membership per message needs a set.
        invalid_offsets = (
            frozenset(capture_quality["invalid_offsets_ns"]) if capture_quality else frozenset()
        )
        lower, upper = (
            _datetime_ns(request.projection.started_at),
            _datetime_ns(request.projection.ended_at),
        )
        for asset in _assets_for_role(request.assets, RecordingAssetRole.SENSOR_DATA):
            for count, (_, channel, message) in enumerate(
                _episode_messages(localized[asset.asset_id], request), start=1
            ):
                if count > _MAX_SENSOR_MESSAGES:
                    raise ContinuousEpisodeProcessingError(
                        "sensor MCAP exceeds the bounded message limit"
                    )
                topic = str(channel.topic)
                if topic not in {"/action", "/observation/state"} or topic not in configured:
                    continue
                timestamp = _episode_sensor_timestamp(
                    int(message.log_time), configured[topic].timestamp_mode, request
                )
                if timestamp is None:
                    continue
                if not lower <= timestamp < upper:
                    continue
                try:
                    body = json.loads(message.data)
                    names, units, values = body["names"], body["units"], body["values"]
                    declaration = ((getattr(request, "capture_snapshot", None) or {}).get("output", {})
                                   .get("features", {}).get("action" if topic == "/action" else "observation.state", {}))
                    required_axes = declaration.get("required_axes")
                    axis_valid = body.get("validity")
                    optional_gaps = (
                        required_axes is not None and isinstance(axis_valid, list) and isinstance(values, list)
                        and len(values) == len(names) == len(axis_valid)
                        and any(v is None for v in values)
                        and all(v is None and name not in required_axes and valid is False
                                or type(v) in (int, float) and math.isfinite(v)
                                for name, v, valid in zip(names, values, axis_valid, strict=True))
                    )
                    masked_missing = bool(
                        capture_quality
                        and int(message.log_time) in invalid_offsets
                        and isinstance(values, list)
                        and any(v is None for v in values)
                        and all(
                            v is None or (type(v) in (int, float) and math.isfinite(v))
                            for v in values
                        )
                    )
                    if (
                        not isinstance(values, list)
                        or not 1 <= len(values) <= 256
                        or len(names) != len(values)
                        or len(units) != len(values)
                        or len(set(names)) != len(names)
                        or any(not isinstance(n, str) or not n for n in names + units)
                        or (
                            not masked_missing and not optional_gaps
                            and any(
                                type(v) not in (int, float) or not math.isfinite(v) for v in values
                            )
                        )
                    ):
                        raise ValueError("invalid vector layout")
                    layout = (tuple(names), tuple(units))
                    if layouts.setdefault(topic, layout) != layout:
                        raise ValueError("vector layout changed")
                    if masked_missing:
                        continue
                    if topic == "/action":
                        actions.append(
                            # The action QC delta excludes every masked axis on either side.
                            ActionObservation(timestamp_ns=timestamp, values=tuple(0.0 if v is None else v for v in values),
                                              validity=axis_valid)
                        )
                    else:
                        joints.append(
                            JointObservation(
                                timestamp_ns=timestamp,
                                positions={name: v for name, v in zip(names, values, strict=True) if v is not None},
                            )
                        )
                except (ValueError, TypeError, KeyError, AttributeError):
                    findings.add("OPENARM_CAPTURE_VECTOR_INVALID")
        if getattr(request, "capture_snapshot", None):
            expected = request.capture_snapshot["output"]["features"]
            for topic, name in (("/observation/state", "observation.state"), ("/action", "action")):
                declaration = expected.get(name)
                if declaration and layouts.get(topic) != (
                    tuple(declaration["names"]),
                    tuple(declaration["units"]),
                ):
                    findings.add("CAPTURE_STRUCTURE_MISMATCH")
        elif layouts.get("/action") != layouts.get("/observation/state"):
            findings.add("OPENARM_CAPTURE_VECTOR_LAYOUT_MISMATCH")
        if not joints or not actions:
            findings.add("OPENARM_CAPTURE_VECTOR_LAYOUT_MISMATCH")
        return tuple(joints), tuple(actions)

    def _sensor_quality_observations(
        self,
        path: Path,
        request: ContinuousEpisodeWorkflowInput,
        *,
        findings: set[str],
        counter: list[int],
        tolerate_declared_gaps: bool = False,
    ) -> Iterator[QualityStreamObservationV1]:
        configured = {sensor.topic: sensor for sensor in request.recording_config.sensors}
        seen: set[str] = set()
        try:
            for count, (schema, channel, message) in enumerate(_episode_messages(path, request), start=1):
                if count > _MAX_SENSOR_MESSAGES:
                    raise ContinuousEpisodeProcessingError(
                        "sensor MCAP exceeds the bounded message limit"
                    )
                topic = str(channel.topic)
                if topic not in configured:
                    findings.add("SENSOR_TOPIC_INVENTORY_MISMATCH")
                    continue
                seen.add(topic)
                if _looks_like_jpeg_message(channel, message.data):
                    findings.add("SENSOR_MCAP_CONTAINS_JPEG")
                if schema is None or not self._decoder.supports(
                    channel.message_encoding, schema.encoding
                ):
                    findings.add("SENSOR_DECODER_UNAVAILABLE")
                else:
                    try:
                        self._decoder.probe(
                            message_encoding=channel.message_encoding,
                            schema_encoding=schema.encoding,
                            schema_name=schema.name,
                            schema_data=schema.data,
                            message_data=message.data,
                        )
                    except Exception:
                        findings.add("SENSOR_DECODE_FAILED")
                timestamp = _episode_sensor_timestamp(
                    int(message.log_time), configured[topic].timestamp_mode, request
                )
                if timestamp is None:
                    continue
                if (
                    _datetime_ns(request.projection.started_at)
                    <= timestamp
                    < _datetime_ns(request.projection.ended_at)
                ):
                    if (
                        request.recording_config.recorder_version
                        in {
                            "openarm-session/v2",
                            "native-mcap-recording/1",
                            "native-mcap-recording/2",
                        }
                        and topic == "/openarm/capture_validity"
                    ):
                        try:
                            validity = json.loads(message.data)
                            if validity.get("valid") is not True and not tolerate_declared_gaps:
                                findings.add("OPENARM_CAPTURE_FRAME_INVALID")
                        except (ValueError, TypeError, AttributeError):
                            findings.add("OPENARM_CAPTURE_VALIDITY_INVALID")
                    counter[0] += 1
                    yield QualityStreamObservationV1(
                        topic=topic,
                        timestamp_ns=timestamp,
                        is_camera=False,
                    )
        except Exception as exc:
            if isinstance(exc, ContinuousEpisodeProcessingError):
                raise
            findings.add("SENSOR_MCAP_INVALID")
        required = {sensor.topic for sensor in request.recording_config.sensors if sensor.required}
        if not required.issubset(seen):
            findings.add("SENSOR_REQUIRED_TOPIC_MISSING")

    def _video_quality_observations(
        self,
        path: Path,
        *,
        request: ContinuousEpisodeWorkflowInput,
        camera: Any,
        findings: set[str],
        preserved=None,
    ) -> Iterator[QualityStreamObservationV1]:
        frame_inventory = path.with_name(f"{path.name}.frames.csv")
        try:
            with span("QC_HEADER_PROBE"):
                probe = subprocess.run(
                    [
                        self._ffprobe,
                        "-v",
                        "error",
                        "-select_streams",
                        "v:0",
                        "-show_entries",
                        "stream=codec_name,width,height,avg_frame_rate,time_base,start_time,duration",
                        "-of",
                        "json",
                        str(path),
                    ],
                    check=True,
                    capture_output=True,
                    text=True,
                    timeout=min(self._timeout, 600),
                )
            payload = json.loads(probe.stdout)
            streams = payload.get("streams")
            if not isinstance(streams, list) or len(streams) != 1:
                raise ValueError("ffprobe inventory is incomplete")
            stream = streams[0]
            if str(stream.get("codec_name", "")).lower() != camera.codec.lower():
                findings.add("VIDEO_CODEC_MISMATCH")
            if not _rate_matches(str(stream.get("avg_frame_rate", "")), camera.fps):
                findings.add("VIDEO_FPS_MISMATCH")
            if str(stream.get("time_base", "")) != (
                f"{camera.time_base_numerator}/{camera.time_base_denominator}"
            ):
                findings.add("VIDEO_TIME_BASE_MISMATCH")
            if camera.width is not None and int(stream.get("width", 0)) != camera.width:
                findings.add("VIDEO_WIDTH_MISMATCH")
            if camera.height is not None and int(stream.get("height", 0)) != camera.height:
                findings.add("VIDEO_HEIGHT_MISMATCH")
            if preserved is not None:
                origin = _datetime_ns(request.projection.started_at) - request.start_offset_ns
                if preserved:
                    yield from self._preserved_video_observations(
                        path, camera, preserved, origin, findings
                    )
                return
            clip_start_ns = request.start_offset_ns - camera.capture_start_offset_ns
            clip_end_ns = request.end_offset_ns - camera.capture_start_offset_ns
            duration_ns = round(float(stream.get("duration") or 0) * 1_000_000_000)
            if clip_start_ns < 0 or clip_end_ns > duration_ns:
                findings.add("VIDEO_EPISODE_WINDOW_MISSING")
            self._decode_video_window(path, clip_start_ns, clip_end_ns)
            with span("QC_FRAME_PROBE"), frame_inventory.open("w", encoding="utf-8") as inventory:
                subprocess.run(
                    [
                        self._ffprobe,
                        "-v",
                        "error",
                        "-select_streams",
                        "v:0",
                        "-read_intervals",
                        (
                            f"{max(0, clip_start_ns) / 1_000_000_000:.9f}%"
                            f"{max(0, clip_end_ns) / 1_000_000_000:.9f}"
                        ),
                        "-show_entries",
                        "frame=best_effort_timestamp_time",
                        "-of",
                        "csv=p=0",
                        str(path),
                    ],
                    check=True,
                    stdout=inventory,
                    stderr=subprocess.PIPE,
                    text=True,
                    timeout=min(self._timeout, 600),
                )
            capture_start_ns = _datetime_ns(request.projection.started_at) - request.start_offset_ns
            previous = -1
            observed = 0
            with frame_inventory.open("r", encoding="utf-8") as inventory:
                for line in inventory:
                    # FFprobe appends an empty CSV side-data column to some keyframes
                    # (for example ``0.000000,``). The requested timestamp is always
                    # the first column, so retain frame zero instead of treating it as
                    # a missing PTS.
                    # FFprobe CSV may put a side-data separator on its own blank
                    # line. It is not a frame with missing timestamps.
                    if not line.strip():
                        continue
                    raw_timestamp = line.strip().split(",", maxsplit=1)[0]
                    if not raw_timestamp or raw_timestamp == "N/A":
                        findings.add("VIDEO_PTS_MISSING")
                        continue
                    pts_ns = round(float(raw_timestamp) * 1_000_000_000)
                    if pts_ns <= previous:
                        findings.add("VIDEO_PTS_NOT_STRICT")
                    previous = pts_ns
                    in_window = clip_start_ns <= pts_ns < clip_end_ns
                    timestamp_ns = capture_start_ns + camera.capture_start_offset_ns + pts_ns
                    if request.recording_config.recorder_version in {
                        "openarm-session/v2",
                        "native-mcap-recording/1",
                        "native-mcap-recording/2",
                    }:
                        from .openarm_grid import frame_at, frame_time

                        frame = frame_at(
                            pts_ns + camera.capture_start_offset_ns,
                            request.alignment_profile.frequency_hz,
                        )
                        first, last = (
                            frame_at(
                                request.start_offset_ns, request.alignment_profile.frequency_hz
                            ),
                            frame_at(request.end_offset_ns, request.alignment_profile.frequency_hz),
                        )
                        in_window = first <= frame < last
                        timestamp_ns = _datetime_ns(request.projection.started_at) + frame_time(
                            frame - first, request.alignment_profile.frequency_hz
                        )
                    if in_window:
                        observed += 1
                        yield QualityStreamObservationV1(
                            topic=camera.modality_key,
                            timestamp_ns=timestamp_ns,
                            is_camera=True,
                            corrupt=False,
                        )
            if not observed:
                findings.add("VIDEO_EPISODE_HAS_NO_FRAMES")
        except FileNotFoundError as exc:
            raise ContinuousEpisodeProcessingError(
                "FFmpeg/FFprobe is unavailable for continuous Episode QC"
            ) from exc
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired, ValueError, TypeError):
            findings.add("VIDEO_DECODE_FAILED")
        finally:
            with suppress(OSError):
                frame_inventory.unlink()

    @staticmethod
    def _preserved_video_observations(path, camera, frames, origin, findings):
        """Decode the CFR media indices selected by the recording's acquisition-time trace."""
        import av

        from hc_data_platform.data_formats.holobrain_depth import parallel_decode
        from hc_data_platform.quality.image_metrics import analyze_rgb_array

        is_depth = camera.modality_key.endswith("_depth") or camera.camera_id.endswith("_depth")
        fps = Fraction(str(camera.fps))
        first = frames[0][0]
        matched = 0
        prev_gray = None
        with span("QC_VIDEO_DECODE"), av.open(str(path)) as container:
            video = container.streams.video[0]
            parallel_decode(video)
            if first:
                container.seek(int(first / fps / video.time_base), stream=video)
            for decoded in container.decode(video):
                if decoded.pts is None:
                    findings.add("VIDEO_PTS_MISSING")
                    return
                media_time = decoded.pts * decoded.time_base
                index = round(media_time * fps)
                if abs(media_time - index / fps) > decoded.time_base / 2:
                    findings.add("VIDEO_PTS_NOT_STRICT")
                    return
                if index < first and matched == 0:
                    continue  # A seek may land on a preceding keyframe.
                expected, offset = frames[matched]
                if index != expected:
                    findings.add("VIDEO_EPISODE_WINDOW_MISSING")
                    return
                if decoded.is_corrupt:
                    findings.add("VIDEO_DECODE_FAILED")
                    yield QualityStreamObservationV1(
                        topic=camera.modality_key, timestamp_ns=origin + offset,
                        is_camera=True, corrupt=True,
                    )
                    return
                visual_kwargs = {}
                if not is_depth:
                    rgb = decoded.reformat(
                        width=min(decoded.width, 64),
                        height=min(decoded.height, 64),
                        format="rgb24",
                    ).to_ndarray()
                    visual = analyze_rgb_array(rgb, prev_gray=prev_gray)
                    prev_gray = visual.gray_small
                    visual_kwargs = {
                        "luma_mean": visual.luma_mean,
                        "fingerprint": visual.fingerprint,
                        "roi_luma_mean": visual.roi_luma_mean,
                        "overexposed_pixel_ratio": visual.overexposed_pixel_ratio,
                        "underexposed_pixel_ratio": visual.underexposed_pixel_ratio,
                        "blur_score": visual.blur_score,
                        "solid_color_ratio": visual.solid_color_ratio,
                        "motion_score": visual.motion_score,
                    }
                yield QualityStreamObservationV1(
                    topic=camera.modality_key, timestamp_ns=origin + offset,
                    is_camera=True, corrupt=False, **visual_kwargs,
                )
                matched += 1
                if matched == len(frames):
                    return
        findings.add("VIDEO_EPISODE_WINDOW_MISSING")

    @timed("QC_VIDEO_DECODE")
    def _decode_video_window(self, path: Path, start_ns: int, end_ns: int) -> None:
        if start_ns < 0 or end_ns <= start_ns:
            raise ValueError("video Episode window is invalid")
        subprocess.run(
            [
                self._ffmpeg,
                "-hide_banner",
                "-loglevel",
                "error",
                "-ss",
                f"{start_ns / 1_000_000_000:.9f}",
                "-i",
                str(path),
                "-t",
                f"{(end_ns - start_ns) / 1_000_000_000:.9f}",
                "-map",
                "0:v:0",
                "-an",
                "-f",
                "null",
                "-",
            ],
            check=True,
            capture_output=True,
            timeout=self._timeout,
        )


    def _put_qc_report(
        self,
        request: ContinuousEpisodeWorkflowInput,
        report_id: str,
        report_sha: str,
        status: str,
        document: Mapping[str, object],
    ) -> None:
        source = request.projection
        connection = self._connection_factory()
        try:
            with connection.cursor() as cursor:
                cursor.execute(
                    """
                    INSERT INTO ingest.recording_episode_qc_reports (
                        organization_id, project_id, region_code, recording_id,
                        episode_id, report_id, report_sha256, status,
                        report_document, created_at
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s)
                    ON CONFLICT (report_id) DO NOTHING
                    """,
                    (
                        source.organization_id,
                        source.project_id,
                        source.region_code,
                        source.recording_id,
                        source.episode_id,
                        report_id,
                        report_sha,
                        status,
                        json.dumps(document, sort_keys=True, separators=(",", ":")),
                        datetime.now(timezone.utc),
                    ),
                )
                cursor.execute(
                    """
                    SELECT report_sha256, status FROM ingest.recording_episode_qc_reports
                     WHERE report_id = %s
                    """,
                    (report_id,),
                )
                row = cursor.fetchone()
                if row is None or (str(row[0]), str(row[1])) != (report_sha, status):
                    raise ContinuousEpisodeProcessingError("QC report identity collision")
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()
