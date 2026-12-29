"""Immutable container facts shared by video presentation workflows."""

from __future__ import annotations

from dataclasses import dataclass
from os import stat_result

SDR_VIDEO_TRANSFERS = frozenset({"bt709", "smpte170m", "bt470bg", "iec61966-2-1"})
FAST_VIDEO_PROBE_BYTES = 64 * 1024


@dataclass(frozen=True, slots=True)
class VideoOpenPolicy:
    """Verified expectations for a reduced-probe attempt on the original file."""

    duration_ms: int
    natural_zero_start: bool
    audio_tracks: int = 1
    probe_bytes: int = FAST_VIDEO_PROBE_BYTES


@dataclass(frozen=True, slots=True)
class FileRevision:
    size_bytes: int
    mtime_ns: int
    ctime_ns: int
    device: int
    inode: int

    @classmethod
    def from_stat(cls, info: stat_result) -> FileRevision:
        return cls(info.st_size, info.st_mtime_ns, info.st_ctime_ns, info.st_dev, info.st_ino)


@dataclass(frozen=True, slots=True)
class VideoMetadata:
    rotation_cw: int | None
    raw_width: int
    raw_height: int
    linux_180_hint: bool = False
    duration_sec: float | None = None
    transfer: str = "unknown"
    codec: str | None = None
    profile: str | None = None
    pixel_format: str | None = None
    natural_zero_start: bool = False
    limited_probe_metadata: bool = False
    self_describing_tracks: bool = False

    @property
    def display_size(self) -> tuple[int, int]:
        if self.rotation_cw in (90, 270):
            return self.raw_height, self.raw_width
        return self.raw_width, self.raw_height
