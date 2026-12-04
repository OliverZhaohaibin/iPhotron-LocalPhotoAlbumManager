from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

import pytest

from tools.sync_release_docs import END, README_PATHS, START

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "tools/sync_release_docs.py"


@pytest.fixture
def release_root(tmp_path: Path) -> Path:
    (tmp_path / "pyproject.toml").write_text('[project]\nversion = "42.1.0"\n', encoding="utf-8")
    for relative in README_PATHS:
        target = tmp_path / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text((ROOT / relative).read_text(encoding="utf-8"), encoding="utf-8")
    return tmp_path


def _run(root: Path, *arguments: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPT), "--root", str(root), *arguments],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=10,
    )


def test_version_bump_syncs_all_readmes_and_check_never_writes(release_root: Path) -> None:
    before = {
        relative: (release_root / relative).read_text(encoding="utf-8") for relative in README_PATHS
    }
    result = _run(release_root, "--check")
    assert result.returncode == 1, result.stdout + result.stderr
    assert "sync_release_docs.py" in result.stdout
    for relative, contents in before.items():
        assert (release_root / relative).read_text(encoding="utf-8") == contents

    result = _run(release_root)
    assert result.returncode == 0, result.stdout + result.stderr
    for relative, original in before.items():
        updated = (release_root / relative).read_text(encoding="utf-8")
        assert updated.split(START)[0] == original.split(START)[0]
        assert updated.split(END)[1] == original.split(END)[1]
        for filename in (
            "iPhotron-42.1.0-windows-x64-setup.exe",
            "iphotron_42.1.0_amd64.deb",
            "iPhotron-42.1.0-x86_64.AppImage",
            "com.github.OliverZhaohaibin.iPhotron-42.1.0-x86_64.flatpak",
        ):
            assert f"/releases/download/v42.1.0/{filename}" in updated
        for command in (
            "sudo apt install ./iphotron_42.1.0_amd64.deb",
            "chmod +x iPhotron-42.1.0-x86_64.AppImage",
            "./iPhotron-42.1.0-x86_64.AppImage",
            "flatpak install --user ./com.github.OliverZhaohaibin.iPhotron-42.1.0-x86_64.flatpak",
        ):
            assert command in updated
        assert re.search(r"^\*\*[^*\n]+\*\* v42\.1\.0", updated, flags=re.MULTILINE)
        for line in original.splitlines():
            if "/extension." in line or "/iphotron-recognition-models-" in line:
                assert line in updated

    result = _run(release_root)
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout == ""
    assert _run(release_root, "--check").returncode == 0


def test_sync_preserves_new_flatpak_identity_when_asset_is_renamed(release_root: Path) -> None:
    path = release_root / README_PATHS[0]
    path.write_text(
        path.read_text(encoding="utf-8").replace(
            "com.github.OliverZhaohaibin.iPhotron-", "io.github.oliverzhaohaibin.iPhotron-"
        ),
        encoding="utf-8",
    )
    result = _run(release_root)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "io.github.oliverzhaohaibin.iPhotron-42.1.0-x86_64.flatpak" in path.read_text(
        encoding="utf-8"
    )


def test_missing_marker_fails_before_writing_other_readmes(release_root: Path) -> None:
    path = release_root / README_PATHS[-1]
    path.write_text(path.read_text(encoding="utf-8").replace(START, ""), encoding="utf-8")
    before = [(release_root / relative).read_bytes() for relative in README_PATHS]

    result = _run(release_root)

    assert result.returncode == 1
    assert "Expected one project-release block" in result.stderr
    assert [(release_root / relative).read_bytes() for relative in README_PATHS] == before
