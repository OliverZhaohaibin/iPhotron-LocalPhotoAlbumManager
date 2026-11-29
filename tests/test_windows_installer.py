"""Exercise the real installer compiler without installing or running its output."""

import os
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
WRAPPER = ROOT / "scripts" / "build_windows_installer.ps1"


def _powershell():
    if os.name != "nt" or not (shell := shutil.which("powershell.exe")):
        pytest.skip("requires Windows PowerShell")
    return shell


def _run_wrapper(tmp_path, *arguments):
    return subprocess.run(
        [_powershell(), "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
         "-File", str(WRAPPER), *map(str, arguments)],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=60,
    )


def test_installer_rejects_missing_standalone_before_compilation(tmp_path):
    result = _run_wrapper(tmp_path, "-BuildDir", tmp_path / "missing build")
    assert result.returncode != 0
    assert "Standalone executable missing" in result.stderr


def test_installer_compiles_spaced_paths_from_another_working_directory(tmp_path):
    import tomllib

    compiler = shutil.which("ISCC.exe")
    if compiler is None:
        for variable in ("ProgramFiles(x86)", "ProgramFiles"):
            candidate = Path(os.environ.get(variable, "")) / "Inno Setup 6" / "ISCC.exe"
            if candidate.is_file():
                compiler = str(candidate)
                break
    if compiler is None:
        pytest.skip("requires Inno Setup 6.5+")
    build = tmp_path / "fixture build"
    standalone = build / "entrypoint.dist"
    nested = standalone / "iPhoto" / "shaders"
    nested.mkdir(parents=True)
    # Inno embeds bytes; it does not execute the application being packaged.
    (standalone / "entrypoint.exe").write_bytes(b"installer fixture only")
    (nested / "fixture.qsb").write_bytes(b"nested payload")
    output = tmp_path / "installer output"
    result = _run_wrapper(
        tmp_path, "-BuildDir", build, "-OutputDir", output, "-IsccPath", compiler,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    version = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]
    installer = output / f"iPhotron-{version}-windows-x64-setup.exe"
    assert installer.stat().st_size > 0
    assert "fixture.qsb" in result.stdout
    for resource in ("Default.isl", "ChineseSimplified.isl", "German.isl",
                     "License.zh-CN.txt", "License.de.txt"):
        assert resource in result.stdout
    assert f"Building iPhotron {version}" in result.stdout


def test_default_installer_languages_and_license_mapping():
    script = (ROOT / "scripts" / "v7.00.iss").read_text(encoding="utf-8-sig")
    languages = script.split("[Languages]", 1)[1].split("[Tasks]", 1)[0]
    entries = [line for line in languages.splitlines() if line.startswith("Name:")]
    assert len(entries) == 3
    assert entries[0].startswith('Name: "english";')
    assert 'Name: "chinesesimp";' in entries[1]
    assert "License.zh-CN.txt" in entries[1]
    assert 'Name: "german";' in entries[2]
    assert "License.de.txt" in entries[2]
    assert "#ifdef" not in languages
    for setting in ("ShowLanguageDialog=yes", "LanguageDetectionMethod=none",
                    "UsePreviousLanguage=no"):
        assert setting in script
    # Both translations retain the canonical English license as well.
    original = (ROOT / "LICENSE").read_text(encoding="utf-8").strip()
    for name in ("License.zh-CN.txt", "License.de.txt"):
        translated = (ROOT / "scripts" / "Languages" / name).read_text(encoding="utf-8-sig")
        assert original in translated
