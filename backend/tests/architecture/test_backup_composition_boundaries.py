from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

CHECKER = Path(__file__).resolve().parents[2] / "tools/check_architecture.py"


@pytest.mark.parametrize(
    ("module", "source"),
    [
        ("restore_cli", "import hc_backup.whole_cli as whole"),
        ("composition", "from hc_backup.whole_cli import _create"),
        ("composition", "from hc_backup import postgresql_cli"),
    ],
)
def test_backup_composition_cannot_import_cli_entrypoints(
    tmp_path: Path, module: str, source: str
) -> None:
    core_init = tmp_path / "hc_data_platform/__init__.py"
    core_init.parent.mkdir(parents=True)
    core_init.write_text("")
    file = tmp_path / "hc_backup" / (module + ".py")
    file.parent.mkdir(parents=True)
    file.write_text(source)
    result = subprocess.run(
        [sys.executable, str(CHECKER), "--source-root", str(tmp_path)],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 1, result.stdout + result.stderr


@pytest.mark.parametrize(
    "source",
    [
        "import hc_backup",
        "from hc_backup.catalog import BackupCatalogService",
        "from hc_backup.contracts import Sha256",
    ],
)
def test_core_platform_cannot_import_detached_hc_backup(tmp_path: Path, source: str) -> None:
    core_file = tmp_path / "hc_data_platform/platform_ops/bad_import.py"
    core_file.parent.mkdir(parents=True)
    core_file.write_text(source)
    result = subprocess.run(
        [sys.executable, str(CHECKER), "--source-root", str(tmp_path)],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 1, result.stdout + result.stderr


def test_importing_restore_and_shared_composition_never_loads_whole_cli() -> None:
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys; import hc_backup.composition; "
            "import hc_backup.restore_cli; "
            'assert "hc_backup.whole_cli" not in sys.modules',
        ],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stdout + result.stderr
