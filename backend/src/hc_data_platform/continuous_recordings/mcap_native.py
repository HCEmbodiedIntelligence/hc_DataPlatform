"""Prepare a standalone MCAP for the existing recording/slicing workbench.

Original bytes remain authoritative. Derived CFR media retains elapsed log time;
missing observations are explicit, never compressed across acquisition gaps.
"""

from pathlib import Path

from mcap.reader import make_reader

from hc_data_platform.episode_store.models import canonical
from hc_data_platform.hc_lerobot.recording_time import (
    LEROBOT_RECORD_REPLAY,
    PHYSICAL_REPLAY_VERSIONS,
    REPLAY_VERSIONS,
)

from .internal.mcap_native_prepare import _prepare as _prepare
from .internal.mcap_native_resolve import (
    include_recorded_depth as include_recorded_depth,
)
from .internal.mcap_native_resolve import (
    inspect as inspect,
)
from .internal.mcap_native_resolve import (
    resolve as resolve,
)
from .internal.mcap_native_support import (
    DEPTH_ENCODER_POOLS as DEPTH_ENCODER_POOLS,
)
from .internal.mcap_native_support import (
    RGB_KEYFRAME_INTERVAL as RGB_KEYFRAME_INTERVAL,
)
from .internal.mcap_native_support import (
    TOPICS as TOPICS,
)
from .internal.mcap_native_support import (
    VERSION as VERSION,
)
from .internal.mcap_native_support import (
    AlignedCameraFrames as AlignedCameraFrames,
)
from .internal.mcap_native_support import (
    capture_stamp as capture_stamp,
)
from .internal.mcap_native_support import (
    decoded as decoded,
)
from .internal.mcap_native_support import (
    depth_contract as depth_contract,
)
from .internal.mcap_native_support import (
    replay_source_stamp as replay_source_stamp,
)
from .internal.mcap_native_support import (
    replay_timing_values as replay_timing_values,
)
from .internal.mcap_native_support import (
    short_gap_fills as short_gap_fills,
)
from .mcap_contracts import CameraMapping as CameraMapping
from .mcap_contracts import McapProcessingConfig as McapProcessingConfig
from .mcap_selection import ALIASES, selected_topics


def prepare(path, destination, config, progress=lambda: None, *, native_cli_receipt=None, preserve_source=False, fill_action_gaps=False, interpolate_short_gaps=False, capture_snapshot=None, source_inventory=None, source_sha256=None, preview_frames=None, training_alignment=None, rgb_keyframe_interval=RGB_KEYFRAME_INTERVAL, depth_encoder_pools=DEPTH_ENCODER_POOLS):
    cfg = McapProcessingConfig.model_validate(config)
    if training_alignment is not None and training_alignment not in REPLAY_VERSIONS:
        raise ValueError(f"Unsupported MCAP training alignment: {training_alignment}")
    options = dict(training_alignment=training_alignment, preserve_source=preserve_source, fill_action_gaps=fill_action_gaps,
                   interpolate_short_gaps=interpolate_short_gaps, preview_frames=preview_frames,
                   rgb_keyframe_interval=rgb_keyframe_interval, depth_encoder_pools=depth_encoder_pools)
    from hc_data_platform.data_formats.depth_evidence import file_hash

    from .motion_task_input import motion_task_input

    original = Path(path)
    cli = None
    if native_cli_receipt is not None:
        from .native_cli_timing import NativeCliTiming
        if training_alignment != LEROBOT_RECORD_REPLAY:
            raise ValueError("Native CLI receipts require physical replay v2")
        cli = NativeCliTiming.load(native_cli_receipt, original, cfg.fps)
        options["cli"] = cli
    with motion_task_input(original, cfg, capture_snapshot, progress, record_replay=training_alignment in REPLAY_VERSIONS) as view:
        projected = view != original
        if cli and projected:
            raise ValueError("Native CLI receipt requires the original OpenArm source topics")
        raw_inventory = source_inventory
        if projected:
            if fill_action_gaps or interpolate_short_gaps:
                raise ValueError("MCAP_MOTION_SOURCE_CONFLICT: task actions must use actual publications")
            if raw_inventory is None or training_alignment in REPLAY_VERSIONS:
                raw_inventory = inspect(original, progress, selected_topics=selected_topics(cfg))
            source_inventory = None  # The original inventory describes physical topics.
            source_sha256 = source_sha256 or file_hash(original)
        if training_alignment in REPLAY_VERSIONS:
            # Worker inventory is a header-only progress report. Derive the same physical
            # channel evidence from the recording on an initial ingest and a cold rebuild.
            with view.open("rb") as stream:
                transport = make_reader(stream).get_header().profile == "hc-episode-mcap/1"
            if cli and transport:
                raise ValueError("Native CLI receipt requires a raw ROS MCAP")
            if not transport:
                from .x1_replay import ordinary_session, prepare_recording

                meta = ordinary_session(view, cfg) if not projected else None
                configured = selected_topics(cfg)
                inspect_topics = configured | {
                    alias for topic in configured
                    for alias in cfg.topic_aliases.get(topic, ALIASES.get(topic, ()))
                }
                depth_topics = {topic for cam in cfg.cameras if cam.kind == "depth"
                                for topic in (cam.topic, *cfg.topic_aliases.get(cam.topic, ALIASES.get(cam.topic, ())))}
                source_inventory = inspect(view, progress, selected_topics=inspect_topics,
                                           depth_profiles=cfg.collection_mode == "RGB" or meta is not None,
                                           depth_topics=depth_topics if training_alignment in PHYSICAL_REPLAY_VERSIONS else ())
                cfg = include_recorded_depth(cfg, source_inventory)
                if meta is not None:
                    if cli:
                        raise ValueError("This receipt describes OpenArm reads, not an X1 session")
                    return prepare_recording(view, destination, cfg, meta, source_inventory, progress,
                                             training_alignment=training_alignment, preview_frames=preview_frames,
                                             rgb_keyframe_interval=rgb_keyframe_interval, depth_encoder_pools=depth_encoder_pools)
        recording, evidence = _prepare(view, destination, cfg, progress,
                                       source_inventory=source_inventory, source_sha256=source_sha256, **options)
        if projected:
            from hc_data_platform.hc_lerobot.motion_capture_projection import (
                COMMAND,
                GRIPS,
                MOTION_CAPTURE_VERSION,
                STATE,
            )

            from .replay.motion_timing import RawTaskTiming
            evidence["inventory"] = raw_inventory
            evidence["motion_capture"] = dict(contract=MOTION_CAPTURE_VERSION, state_topic=STATE,
                                               published_action_topic=COMMAND, logical_grip_topic=GRIPS,
                                               raw_sha256=source_sha256,
                                               raw_timing=RawTaskTiming(original, capture_snapshot).report(),
                                               training_timeline=evidence.get("training_timeline", "one causal vector per measured state"))
            if selected := evidence.get("selected_mcap"):
                selected["contents"] = "derived task vectors; original publications retained in Raw"
            if "selected_mcap" in evidence:
                evidence["selected_mcap"]["source_size_bytes"] = original.stat().st_size
            (Path(destination) / "mcap-provenance.json").write_bytes(canonical(evidence))
        return recording, evidence

