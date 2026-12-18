"""Tests for centralized ingest limits, inactive quality codes, and bridge eligibility."""

from __future__ import annotations

import ast
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from hc_data_platform.capture_schemes import quality_library
from hc_data_platform.episode_store import mcap_export
from hc_data_platform.ingest import limits
from hc_data_platform.lerobot_imports import source_profile
from hc_data_platform.robot_ingest.recording_bridge import (
    ELIGIBLE_CAPTURE_MODE,
    ELIGIBLE_OPENARM_RECORDING_VERSIONS,
    ELIGIBLE_SOURCE_FORMAT,
    ELIGIBLE_SOURCE_FORMAT_VERSION,
    ELIGIBLE_UPLOAD_STATE,
    diagnose_bridge_eligibility,
    eligible,
)


def _make_upload(
    *,
    state: str = "COMMITTED",
    source_format: str = "CAPTURE_BUNDLE",
    source_format_version: str = "2",
    capture_mode: str = "CONTINUOUS",
    format_metadata: object = None,
) -> SimpleNamespace:
    if format_metadata is None:
        format_metadata = {"openarm_recording": {"version": 2}}
    return SimpleNamespace(
        state=SimpleNamespace(value=state),
        source_format=source_format,
        source_format_version=source_format_version,
        capture_mode=SimpleNamespace(value=capture_mode),
        manifest=SimpleNamespace(format_metadata=format_metadata),
    )


def test_ingest_limits_centralize_quota_and_transport_constants() -> None:
    assert limits.MAX_UPLOAD_ASSETS == 4096
    assert limits.MAX_RECORDING_ASSETS == 4095
    assert limits.MAX_LEROBOT_IMPORT_EPISODES == 10_000
    assert limits.MAX_MCAP_EXPORT_ATTACHMENT_BYTES == 8 * 1024**2
    assert limits.LEROBOT_TRANSIENT_SUFFIXES == (".part", ".lock", ".incomplete", ".oss-download")

    assert source_profile.MAX_LEROBOT_IMPORT_EPISODES is limits.MAX_LEROBOT_IMPORT_EPISODES
    assert source_profile.LEROBOT_TRANSIENT_SUFFIXES is limits.LEROBOT_TRANSIENT_SUFFIXES
    assert mcap_export.MAX_ATTACHMENT == limits.MAX_MCAP_EXPORT_ATTACHMENT_BYTES


def test_ingest_limits_imports_pure_stdlib_only() -> None:
    script = """
import importlib, importlib.abc, sys
blocked = ('psycopg', 'sqlalchemy', 'boto3', 'oss2', 'pyarrow', 'lance', 'numpy',
           'fastapi', 'temporalio', 'hc_data_platform.runtime')
class NoImplementation(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if any(fullname == prefix or fullname.startswith(prefix + '.') for prefix in blocked):
            raise AssertionError('limits loaded implementation: ' + fullname)
sys.meta_path.insert(0, NoImplementation())
mod = importlib.import_module('hc_data_platform.ingest.limits')
assert mod.MAX_UPLOAD_ASSETS == 4096
assert mod.MAX_MCAP_EXPORT_ATTACHMENT_BYTES == 8 * 1024**2
"""
    result = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True)
    assert result.returncode == 0, result.stdout + result.stderr


def test_inactive_engine_codes_have_explicit_reasons() -> None:
    assert (
        frozenset(quality_library.INACTIVE_ENGINE_CODE_REASONS)
        == quality_library.INACTIVE_ENGINE_CODES
    )
    for code in quality_library.INACTIVE_ENGINE_CODES:
        reason = quality_library.INACTIVE_ENGINE_CODE_REASONS[code]
        assert isinstance(reason, str) and reason.strip()


@pytest.mark.parametrize("version", sorted(ELIGIBLE_OPENARM_RECORDING_VERSIONS))
def test_bridge_eligibility_accepts_supported_openarm_versions(version: int) -> None:
    upload = _make_upload(format_metadata={"openarm_recording": {"version": version}})
    ok, reasons = diagnose_bridge_eligibility(upload)
    assert ok is True
    assert reasons == ()
    assert eligible(upload) is True


def test_bridge_eligibility_constants_match_contract() -> None:
    assert ELIGIBLE_UPLOAD_STATE == "COMMITTED"
    assert ELIGIBLE_SOURCE_FORMAT == "CAPTURE_BUNDLE"
    assert ELIGIBLE_SOURCE_FORMAT_VERSION == "2"
    assert ELIGIBLE_CAPTURE_MODE == "CONTINUOUS"
    assert set(ELIGIBLE_OPENARM_RECORDING_VERSIONS) == {1, 2}


@pytest.mark.parametrize(
    ("overrides", "expected_fragment"),
    [
        ({"state": "PENDING"}, "upload state must be COMMITTED"),
        ({"source_format": "MCAP"}, "source_format must be CAPTURE_BUNDLE"),
        ({"source_format_version": "1"}, "source_format_version must be 2"),
        ({"capture_mode": "EPISODE"}, "capture_mode must be CONTINUOUS"),
        ({"format_metadata": {}}, "openarm_recording.version"),
        ({"format_metadata": {"openarm_recording": "bad"}}, "openarm_recording.version"),
        ({"format_metadata": {"openarm_recording": {"version": 3}}}, "openarm_recording.version"),
    ],
)
def test_bridge_eligibility_reports_single_failure_reason(
    overrides: dict[str, object], expected_fragment: str
) -> None:
    upload = _make_upload(**overrides)
    ok, reasons = diagnose_bridge_eligibility(upload)
    assert ok is False
    assert len(reasons) == 1
    assert expected_fragment in reasons[0]
    assert eligible(upload) is False


def test_bridge_eligibility_collects_all_failure_reasons_in_order() -> None:
    upload = _make_upload(
        state="FAILED",
        source_format="MCAP",
        source_format_version="9",
        capture_mode="EPISODE",
        format_metadata={"openarm_recording": {"version": 99}},
    )
    ok, reasons = diagnose_bridge_eligibility(upload)
    assert ok is False
    assert len(reasons) == 5
    assert "upload state" in reasons[0]
    assert "source_format " in reasons[1]
    assert "source_format_version" in reasons[2]
    assert "capture_mode" in reasons[3]
    assert "openarm_recording.version" in reasons[4]
    assert eligible(upload) is False


def test_native_reference_has_no_import_dependency_on_native_sources() -> None:
    from hc_data_platform.episode_store import native_reference, native_sources

    tree = ast.parse(Path(native_reference.__file__).read_text(encoding="utf-8"))
    imported = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            imported.append(node.module or "")
            imported.extend(alias.name for alias in node.names)
    assert not any("native_sources" in name for name in imported), imported
    assert native_sources.read_json is native_reference.read_json
    assert native_sources.reference is native_reference.reference
