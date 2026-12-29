"""Desktop capability gate and GUI-thread-only retry history for original video."""

from __future__ import annotations

from collections import OrderedDict
import os
from pathlib import Path
import sys

from PySide6.QtCore import qVersion

from iPhoto.domain.video_metadata import FileRevision


def fast_open_enabled(path: Path | None, *, preview: bool = False) -> bool:
    if (
        path is None or path.suffix.lower() not in {".mov", ".mp4"}
        or sys.platform not in {"darwin", "win32"}
        or os.environ.get("IPHOTO_VIDEO_FAST_OPEN", "1") == "0"
        or os.environ.get("QT_MEDIA_BACKEND", "").strip().lower() not in {"", "ffmpeg"}
    ):
        return False
    return not preview or (
        os.environ.get("IPHOTO_PREVIEW_BACKEND", "auto").lower() != "raster"
        and os.environ.get("IPHOTO_WINDOWS_THREADED_PREVIEW") != "1"
    )


def probe_key(path: Path, revision: FileRevision) -> tuple:
    return path, revision, qVersion(), os.environ.get("QT_MEDIA_BACKEND")


# Both players use the same backend but retain independent media generations.
probe_failures: OrderedDict[tuple, None] = OrderedDict()


def failed_sources() -> frozenset[tuple[Path, FileRevision]]:
    """Snapshot on the GUI thread before handing preparation to a worker."""
    return frozenset(
        (path, revision) for path, revision, version, backend in probe_failures
        if version == qVersion() and backend == os.environ.get("QT_MEDIA_BACKEND")
    )


def remember_probe_failure(key: tuple) -> None:
    probe_failures[key] = None
    probe_failures.move_to_end(key)
    if len(probe_failures) > 128:
        probe_failures.popitem(last=False)
