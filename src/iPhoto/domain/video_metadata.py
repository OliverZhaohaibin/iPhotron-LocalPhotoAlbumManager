"""Immutable container facts shared by video presentation workflows."""

from __future__ import annotations

from dataclasses import dataclass

SDR_VIDEO_TRANSFERS = frozenset({"bt709", "smpte170m", "bt470bg", "iec61966-2-1"})


@dataclass(frozen=True, slots=True)
class VideoMetadata:
    rotation_cw: int | None
    raw_width: int
    raw_height: int
    linux_180_hint: bool = False
    duration_sec: float | None = None
    transfer: str = "unknown"

    @property
    def display_size(self) -> tuple[int, int]:
        if self.rotation_cw in (90, 270):
            return self.raw_height, self.raw_width
        return self.raw_width, self.raw_height
