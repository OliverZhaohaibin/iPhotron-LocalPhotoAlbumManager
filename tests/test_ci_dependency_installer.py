from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
INSTALLER = ROOT / "tools/install_ci_dependencies.py"
IO_ERROR = "ERROR: Could not install packages due to an OSError: [Errno 5] Input/output error\n"


def _install(
    tmp_path: Path, responses: list[tuple[int, str]],
) -> tuple[subprocess.CompletedProcess[str], list[list[str]]]:
    # Run the real installer CLI with a fake pip module, without touching the
    # test interpreter's installed packages or contacting a package index.
    package = tmp_path / "pip"
    package.mkdir()
    (package / "__init__.py").touch()
    (package / "__main__.py").write_text(
        "import json, sys\n"
        "from pathlib import Path\n"
        "record = Path('commands.json')\n"
        "commands = json.loads(record.read_text()) if record.exists() else []\n"
        "commands.append(sys.argv[1:])\n"
        "record.write_text(json.dumps(commands))\n"
        "responses = json.loads(Path('responses.json').read_text())\n"
        "status, output = responses[len(commands) - 1]\n"
        "print(output, end='')\n"
        "raise SystemExit(status)\n",
        encoding="utf-8",
    )
    (tmp_path / "responses.json").write_text(json.dumps(responses), encoding="utf-8")
    result = subprocess.run(
        [sys.executable, str(INSTALLER), "-e", "project path with spaces[test]"],
        cwd=tmp_path,
        env={**os.environ, "PYTHONPATH": str(tmp_path)},
        capture_output=True,
        text=True,
        timeout=20,
    )
    commands = json.loads((tmp_path / "commands.json").read_text())
    return result, commands


def test_success_checks_dependencies_without_reinstalling(tmp_path: Path) -> None:
    result, commands = _install(tmp_path, [(0, "Installed\n"), (0, "No broken requirements\n")])

    assert result.returncode == 0, result.stdout + result.stderr
    assert len(commands) == 2
    assert commands[0][0] == "install"
    assert commands[0][-2:] == ["-e", "project path with spaces[test]"]
    assert "--verbose" in commands[0]
    assert "--progress-bar=off" in commands[0]
    assert "--force-reinstall" not in commands[0]
    assert commands[1][0] == "check"
    assert "retrying" not in result.stdout


@pytest.mark.parametrize(
    "output",
    [IO_ERROR, "ERROR: Could not install packages due to an OSError.\n"
     "Traceback (most recent call last):\nOSError: [Errno 5] Input/output error\n"],
    ids=["pip-summary", "verbose-traceback"],
)
def test_io_error_retries_with_fresh_downloads_and_full_reinstall(
    tmp_path: Path, output: str,
) -> None:
    result, commands = _install(tmp_path, [(1, output), (0, "Installed\n"), (0, "Healthy\n")])

    assert result.returncode == 0, result.stdout + result.stderr
    assert len(commands) == 3
    retry = commands[1]
    assert retry[0] == "install"
    assert "--no-cache-dir" in retry
    assert "--force-reinstall" in retry
    assert retry[-2:] == commands[0][-2:]
    assert commands[2][0] == "check"
    assert output in result.stdout
    assert result.stdout.count("retrying once") == 1


@pytest.mark.parametrize(
    "output",
    [
        "ERROR: ResolutionImpossible: conflicting dependencies\n",
        "OSError: [Errno 13] Permission denied\n",
        "OSError: [Errno 28] No space left on device\n",
        "ERROR: No matching distribution found\n",
    ],
)
def test_other_installation_errors_preserve_failure_without_retry(
    tmp_path: Path, output: str,
) -> None:
    result, commands = _install(tmp_path, [(7, output)])

    assert result.returncode == 7
    assert len(commands) == 1
    assert output in result.stdout
    assert "retrying" not in result.stdout


def test_persistent_io_error_fails_after_one_retry(tmp_path: Path) -> None:
    result, commands = _install(tmp_path, [(1, IO_ERROR), (3, IO_ERROR)])

    assert result.returncode == 3
    assert len(commands) == 2
    assert all(command[0] == "install" for command in commands)
    assert result.stdout.count("retrying once") == 1


def test_dependency_check_failure_is_not_hidden_or_retried(tmp_path: Path) -> None:
    result, commands = _install(tmp_path, [(0, "Installed\n"), (1, "Broken dependency\n")])

    assert result.returncode == 1
    assert len(commands) == 2
    assert commands[-1][0] == "check"
    assert "Broken dependency" in result.stdout
    assert "retrying" not in result.stdout
