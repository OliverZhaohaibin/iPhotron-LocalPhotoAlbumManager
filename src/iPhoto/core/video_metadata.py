"""Parse ffprobe facts without owning probing or presentation state."""

from __future__ import annotations

import math
from collections.abc import Mapping

from ..domain.video_metadata import VideoMetadata


def _primary_video_stream(streams: object) -> tuple[dict, int, int]:
    selected = None
    for stream in streams if isinstance(streams, list) else ():
        if not isinstance(stream, dict) or stream.get("codec_type") != "video":
            continue
        disposition = stream.get("disposition") or {}
        if disposition.get("attached_pic"):
            continue
        try:
            width, height = int(stream.get("width") or 0), int(stream.get("height") or 0)
        except (TypeError, ValueError):
            continue
        if width <= 0 or height <= 0:
            continue
        if disposition.get("default"):
            return stream, width, height
        if selected is None:
            selected = stream, width, height
    if selected is None:
        raise ValueError("No valid video stream metadata")
    return selected


def video_metadata_from_probe(meta: Mapping) -> VideoMetadata:
    stream, width, height = _primary_video_stream(meta.get("streams"))
    tags = stream.get("tags") or {}
    rotation = float(tags.get("rotate") or 0)
    side_data = stream.get("side_data_list") or []
    for item in side_data if isinstance(side_data, list) else ():
        if isinstance(item, dict) and item.get("side_data_type") == "Display Matrix":
            # Display-matrix rotation is CCW. Legacy rotate tags are CW.
            rotation = -float(item.get("rotation") or 0)
            break
    if not math.isfinite(rotation):
        raise ValueError("Invalid video rotation")
    clockwise = int(round(rotation / 90.0) * 90) % 360
    format_info = meta.get("format") or {}
    format_tags = format_info.get("tags") or {}
    apple = (
        str(format_tags.get("major_brand", "")).strip().lower() == "qt"
        or "core media video" in str(tags.get("handler_name", "")).lower()
    )
    # Match the player's container timeline: Live Photo video samples may
    # end before audio/metadata tracks, so stream duration can truncate trim.
    duration = format_info.get("duration") or stream.get("duration")
    try:
        duration = float(duration)
        duration = duration if math.isfinite(duration) and duration > 0 else None
    except (TypeError, ValueError):
        duration = None
    return VideoMetadata(
        clockwise,
        width,
        height,
        clockwise == 180 and apple,
        duration,
        str(stream.get("color_transfer") or "unknown").lower(),
    )
