from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SHELL_DRIVERS = ("build_nuitka_fast.sh", "build_nuitka_macos.sh")
DATABASE_NAME = "rg_cities1000.csv"


def _package(tmp_path: Path, database: str | None, query_result: str = "[{'name': 'London'}]") -> Path:
    package = tmp_path / "selected environment with spaces" / "reverse_geocoder"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text(
        "class RGeocoder:\n"
        "    def __init__(self, *, mode, verbose):\n"
        "        assert mode == 1 and verbose is False\n"
        "    def query(self, coordinates):\n"
        "        assert coordinates == [(51.5074, -0.1278)]\n"
        f"        return {query_result}\n",
        encoding="utf-8",
    )
    database_path = package / DATABASE_NAME
    if database is not None:
        database_path.write_text(database, encoding="utf-8")
    return database_path


def _probe(driver: str) -> str:
    script = (ROOT / "scripts" / driver).read_text(encoding="utf-8")
    probe = re.search(r"GEOCODING_DATA_SOURCE=.*?<<'PY'\n(.*?)\nPY\n", script, re.DOTALL)
    assert probe is not None
    return probe[1]


@pytest.mark.parametrize("driver", SHELL_DRIVERS)
@pytest.mark.parametrize("database", [None, "", "lat,lon,name\n"])
def test_shell_geocoding_preflight_checks_data_before_import_and_resolves_selected_package(
    tmp_path: Path, driver: str, database: str | None,
) -> None:
    database_path = _package(tmp_path, database)
    if not database:
        (database_path.parent / "__init__.py").write_text(
            "raise RuntimeError('must not import before checking data')\n", encoding="utf-8",
        )
    result = subprocess.run(
        [sys.executable, "-B", "-c", _probe(driver)],
        cwd=tmp_path,
        env={**os.environ, "PYTHONPATH": str(database_path.parent.parent)},
        capture_output=True,
        text=True,
        timeout=15,
    )
    if database:
        assert result.returncode == 0, result.stderr
        assert Path(result.stdout.strip()) == database_path.resolve()
    else:
        assert result.returncode != 0
        assert "Required offline geocoding database is missing or empty" in result.stderr
        assert "must not import" not in result.stderr


@pytest.mark.parametrize("driver", SHELL_DRIVERS)
@pytest.mark.parametrize("query_result", ["[]", "[{'name': ''}]"])
def test_shell_geocoding_preflight_rejects_failed_lookup(
    tmp_path: Path, driver: str, query_result: str,
) -> None:
    database_path = _package(tmp_path, "lat,lon,name\n", query_result)
    result = subprocess.run(
        [sys.executable, "-B", "-c", _probe(driver)],
        cwd=tmp_path,
        env={**os.environ, "PYTHONPATH": str(database_path.parent.parent)},
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert result.returncode != 0
    assert "Offline reverse geocoding preflight returned no place name" in result.stderr


@pytest.mark.parametrize("driver", SHELL_DRIVERS)
def test_shell_geocoding_preflight_with_installed_database(tmp_path: Path, driver: str) -> None:
    result = subprocess.run(
        [sys.executable, "-B", "-c", _probe(driver)],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert Path(result.stdout.strip()).is_file()


@pytest.mark.skipif(
    sys.platform == "win32" or shutil.which("bash") is None, reason="requires a POSIX shell",
)
@pytest.mark.parametrize("packaged_database", ["missing", "empty", "present"])
def test_linux_build_collects_database_and_rejects_incomplete_output(
    tmp_path: Path, packaged_database: str,
) -> None:
    driver = tmp_path / "scripts/build_nuitka_fast.sh"
    driver.parent.mkdir()
    shutil.copy2(ROOT / "scripts" / driver.name, driver)
    shutil.copy2(ROOT / "pyproject.toml", tmp_path / "pyproject.toml")
    database_path = _package(tmp_path, "lat,lon,name\n")
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    python_driver = fake_bin / "python"
    python_driver.write_text(
        f"#!{sys.executable}\n"
        "import json, os, shutil, sys\n"
        "from pathlib import Path\n"
        "arguments = sys.argv[1:]\n"
        "if arguments[:2] == ['-m', 'nuitka']:\n"
        "    Path('nuitka-args.json').write_text(json.dumps(arguments))\n"
        "    output = Path('dist/entrypoint.dist')\n"
        "    output.mkdir()\n"
        "    (output / 'entrypoint.bin').touch()\n"
        "    for argument in arguments:\n"
        "        if argument.startswith('--include-data-files='):\n"
        "            source, target = argument.removeprefix('--include-data-files=').split('=')\n"
        "            if os.environ['PACKAGED_DATABASE'] != 'missing':\n"
        "                destination = output / target\n"
        "                destination.parent.mkdir(parents=True)\n"
        "                shutil.copy2(source, destination)\n"
        "                if os.environ['PACKAGED_DATABASE'] == 'empty':\n"
        "                    destination.write_bytes(b'')\n"
        "elif arguments[0] == 'tools/recognition_packaging.py':\n"
        "    pass\n"
        "elif arguments[0] == 'tools/build_manifest.py':\n"
        "    Path('dist/build-manifest.json').write_text('{}')\n"
        "else:\n"
        "    os.execv(sys.executable, [sys.executable, *arguments])\n",
        encoding="utf-8",
    )
    python_driver.chmod(0o755)
    result = subprocess.run(
        ["bash", str(driver)],
        cwd=tmp_path,
        env={
            **os.environ,
            "PATH": f"{fake_bin}{os.pathsep}{os.environ['PATH']}",
            "PYTHONPATH": str(database_path.parent.parent),
            # macOS Bash 3 rejects the Linux driver's empty optional-model array
            # under nounset. Exercise its explicit-model profile on all hosts.
            "IPHOTO_RECOGNITION_BUNDLE_MODELS": str(tmp_path / "model source"),
            "PACKAGED_DATABASE": packaged_database,
        },
        capture_output=True,
        text=True,
        timeout=30,
    )
    recorded_args = tmp_path / "nuitka-args.json"
    assert recorded_args.is_file(), result.stdout + result.stderr
    arguments = json.loads(recorded_args.read_text())
    assert "--include-package=reverse_geocoder" in arguments
    assert f"--include-data-files={database_path}=reverse_geocoder/{DATABASE_NAME}" in arguments
    manifest = tmp_path / "dist/build-manifest.json"
    if packaged_database == "present":
        assert result.returncode == 0, result.stdout + result.stderr
        assert manifest.is_file()
        assert (tmp_path / "dist/entrypoint.dist/reverse_geocoder" / DATABASE_NAME).read_bytes() == (
            database_path.read_bytes()
        )
    else:
        assert result.returncode != 0
        assert "packaged offline geocoding database is missing or empty" in result.stderr
        assert not manifest.exists()
