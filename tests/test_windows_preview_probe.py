"""Opt-in regression against actual desktop pixels, outside pytest Qt mocks."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest


@pytest.mark.windows_compositor
@pytest.mark.skipif(
    sys.platform != "win32" or os.environ.get("IPHOTO_RUN_WINDOWS_COMPOSITOR_TESTS") != "1",
    reason="requires an idle, visible Windows desktop and explicit compositor-test opt-in",
)
def test_preview_handoffs_keep_current_content_and_transparent_corners(tmp_path):
    root = Path(__file__).resolve().parents[1]
    output = tmp_path / "preview-probe"
    environment = dict(os.environ, QT_QPA_PLATFORM="windows", IPHOTO_RHI_BACKEND="opengl")
    completed = subprocess.run(
        [
            sys.executable,
            str(root / "tools/windows_preview_probe.py"),
            "--output-dir",
            str(output),
            "--repetitions",
            "3",
        ],
        cwd=root,
        env=environment,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert completed.returncode == 0, completed.stdout + completed.stderr
    result = json.loads((output / "result.json").read_text(encoding="utf-8"))
    assert result["passed"] and not result["errors"]
    assert {sample["profile"] for sample in result["samples"]} == {"raw", "edited", "live_motion"}
    assert all(sample["matching_captures"] > 0 for sample in result["samples"])
    assert all(sample["opening_checked"] for sample in result["samples"][1:])
