"""Install CI dependencies, recovering once from pip's intermittent EIO failure.

Keep verbose tracebacks in the job log so persistent runner I/O failures identify
the failing operation. Dependency, permission and disk-full errors fail directly.
"""

from __future__ import annotations

import subprocess
import sys
import time
from collections.abc import Sequence


def _run_pip(arguments: Sequence[str]) -> tuple[int, bool]:
    io_error = False
    with subprocess.Popen(
        [sys.executable, "-m", "pip", *arguments],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
    ) as process:
        assert process.stdout is not None
        for line in process.stdout:
            print(line, end="", flush=True)
            if "OSError:" in line and "[Errno 5] Input/output error" in line:
                io_error = True
        return process.wait(), io_error


def install_dependencies(arguments: Sequence[str]) -> int:
    for attempt in range(2):
        options = ["install", "--verbose", "--progress-bar=off", "--disable-pip-version-check"]
        if attempt:
            # A failed wheel extraction can leave installed metadata with missing
            # files. Reinstall the requested dependency closure instead of skipping it.
            options.extend(("--no-cache-dir", "--force-reinstall"))
        status, io_error = _run_pip([*options, *arguments])
        if status == 0:
            return _run_pip(["check", "--disable-pip-version-check"])[0]
        if not io_error or attempt:
            return status
        print(
            "pip encountered an I/O error (Errno 5); retrying once with fresh downloads "
            "and a full reinstall.",
            flush=True,
        )
        time.sleep(2)
    raise AssertionError("unreachable")


if __name__ == "__main__":
    raise SystemExit(install_dependencies(sys.argv[1:]))
