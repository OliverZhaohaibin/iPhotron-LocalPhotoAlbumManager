"""Parse ffprobe facts without owning probing or presentation state."""

from __future__ import annotations

import math
from dataclasses import replace
from collections.abc import Mapping

from ..domain.video_metadata import SDR_VIDEO_TRANSFERS, VideoMetadata


def primary_video_stream(streams: object, *, require_geometry: bool = True) -> tuple[dict, int, int]:
    """Select the default motion track, allowing duration-only probes to omit geometry."""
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
        if (require_geometry or "width" in stream or "height" in stream) and (width <= 0 or height <= 0):
            continue
        if disposition.get("default"):
            return stream, width, height
        if selected is None:
            selected = stream, width, height
    if selected is None:
        raise ValueError("No valid video stream metadata")
    return selected


def _stream_rotation_cw(stream: dict, *, require_quarter_turn: bool = False) -> int:
    tags = stream.get("tags") or {}
    rotation = float(tags.get("rotate") or 0)
    side_data = stream.get("side_data_list") or []
    for item in side_data if isinstance(side_data, list) else ():
        if isinstance(item, dict) and item.get("side_data_type") == "Display Matrix":
            # Display-matrix rotation is CCW. Legacy rotate tags are CW.
            angle = item.get("rotation")
            if angle is None and require_quarter_turn:
                raise ValueError("Missing video display matrix rotation")
            rotation = -float(angle or 0)
            break
    if not math.isfinite(rotation):
        raise ValueError("Invalid video rotation")
    snapped = round(rotation / 90.0) * 90
    if require_quarter_turn and abs(rotation - snapped) > 0.1:
        raise ValueError("Unsupported video display matrix rotation")
    return int(snapped) % 360


def video_metadata_from_probe(meta: Mapping, *, header_only: bool = False) -> VideoMetadata:
    stream, width, height = primary_video_stream(meta.get("streams"))
    tags = stream.get("tags") or {}
    clockwise = _stream_rotation_cw(stream, require_quarter_turn=header_only)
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
    codec = stream.get("codec_name")
    try:
        # Leave edit-list offsets, missing timestamps, and other containers on
        # the explicit seek path. Qt positions alone cannot prove this origin.
        natural_zero_start = (
            "mov" in str(format_info.get("format_name", "")).split(",")
            and codec == "h264" and stream.get("codec_tag_string") == "avc1"
            and sum(
                isinstance(track, Mapping) and track.get("codec_type") == "video"
                and not (track.get("disposition") or {}).get("attached_pic")
                for track in meta["streams"]
            ) == 1
            and float(format_info["start_time"]) == float(stream["start_time"]) == 0
            and int(stream["start_pts"]) == 0
        )
    except (KeyError, TypeError, ValueError, OverflowError):
        natural_zero_start = False
    return VideoMetadata(
        clockwise,
        width,
        height,
        clockwise == 180 and apple,
        duration,
        str(stream.get("color_transfer") or "unknown").lower(),
        codec,
        stream.get("profile"),
        stream.get("pix_fmt"),
        natural_zero_start,
    )


def video_metadata_from_preview_header(meta: Mapping) -> VideoMetadata | None:
    """Accept only self-describing AVC tracks in the QuickTime/MP4 family."""
    format_info = meta.get("format") or {}
    if "mov" not in str(format_info.get("format_name", "")).split(","):
        return None
    tracks = [
        stream for stream in meta.get("streams") or ()
        if isinstance(stream, dict) and stream.get("codec_type") == "video"
        and not (stream.get("disposition") or {}).get("attached_pic")
    ]
    if len(tracks) != 1:
        return None
    track = tracks[0]
    if (
        track.get("codec_name") != "h264"
        or track.get("codec_tag_string") != "avc1"
        or track.get("sample_aspect_ratio") != "1:1"
    ):
        return None
    facts = video_metadata_from_probe(meta, header_only=True)
    if facts.duration_sec is None or facts.transfer not in SDR_VIDEO_TRANSFERS:
        return None
    return facts


def fast_video_header(meta: Mapping) -> VideoMetadata | None:
    """Validate metadata available without decoding packets, including the audio track."""
    fmt = meta.get("format") or {}
    if "mov" not in str(fmt.get("format_name", "")).split(","):
        return None
    tracks = meta.get("streams") or ()
    video, = (track for track in tracks if track.get("codec_type") == "video")
    audio, = (track for track in tracks if track.get("codec_type") == "audio")
    if (
        (video.get("codec_name"), video.get("codec_tag_string")) not in {("h264", "avc1"), ("hevc", "hvc1")}
        or video.get("sample_aspect_ratio") != "1:1"
        or int(video.get("extradata_size", 0)) <= 0
        or int(audio.get("channels", 0)) <= 0 or int(audio.get("sample_rate", 0)) <= 0
        or not (str(audio.get("codec_name")).startswith("pcm_") or (
            audio.get("codec_name") == "aac" and int(audio.get("extradata_size", 0)) > 0
        ))
    ):
        return None
    facts = video_metadata_from_probe(meta, header_only=True)
    if facts.transfer not in SDR_VIDEO_TRANSFERS:
        return None
    # -nofind_stream_info can omit format.start_time and format.duration.
    # Never infer the timeline of an edit list or a shorter video track.
    durations = [float(track["duration"]) for track in (video, audio)]
    if (
        any(not math.isfinite(value) or value <= 0 for value in durations)
        or abs(durations[0] - durations[1]) > 0.001
        or any(int(track["start_pts"]) != 0 or float(track["start_time"]) != 0 for track in (video, audio))
        or float(fmt.get("start_time", 0)) != 0
    ):
        return None
    return replace(facts, duration_sec=max(durations), natural_zero_start=True, self_describing_tracks=True)
