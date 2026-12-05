"""Version-checked FFmpeg metadata adapter; never called from a paint/input path."""

from __future__ import annotations

from collections.abc import Mapping, Callable
from pathlib import Path
from typing import Any

from ...domain.video_metadata import VideoMetadata
from ...errors import ExternalToolError
from ...utils.ffmpeg import probe_video_metadata


class FileVideoMetadataService:
    def prepare(
        self,
        path: Path,
        hints: Mapping[str, Any],
        *,
        allow_qt_fallback: bool = False,
        cancelled: Callable[[], bool] | None = None,
    ) -> tuple[Path, int, int, VideoMetadata]:
        path = path.expanduser().resolve()
        for _attempt in range(2):
            before = path.stat()
            version = (
                before.st_size,
                before.st_mtime_ns,
                before.st_ctime_ns,
                before.st_dev,
                before.st_ino,
            )
            # Index size/mtime alone cannot prove that a same-size, copy2-style
            # replacement retained the indexed orientation. Probe once per full
            # file identity; the shared cache handles subsequent presses.
            try:
                facts = probe_video_metadata(path, cancelled=cancelled)
            except (ExternalToolError, ValueError, TypeError):
                if not allow_qt_fallback:
                    raise
                facts = VideoMetadata(None, 0, 0)
            after = path.stat()
            if version == (
                after.st_size,
                after.st_mtime_ns,
                after.st_ctime_ns,
                after.st_dev,
                after.st_ino,
            ):
                return path, version[0], version[1], facts
        raise OSError("Video changed during metadata preparation")
