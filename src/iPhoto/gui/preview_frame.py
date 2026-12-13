"""Owned planes for a Windows preview frame handed from the decoder to QRhi."""

from __future__ import annotations

from contextlib import nullcontext
from dataclasses import dataclass
from typing import TYPE_CHECKING

from PySide6.QtCore import QByteArray

from iPhoto.gui.detail_profile import render_stage

if TYPE_CHECKING:
    from PySide6.QtMultimedia import QVideoFrame, QVideoFrameFormat


def copy_video_plane(source: memoryview, byte_count: int, *, profile=None) -> QByteArray:
    """Copy a mapped plane into upload-owned storage before the frame is unmapped."""
    try:
        with (render_stage(profile, "video_qbytearray_copy", bytes_copied=byte_count)
              if profile is not None else nullcontext()):
            owned = QByteArray()
            owned.resize(byte_count)
            with memoryview(owned) as destination:
                destination[:] = source[:byte_count]
    except (BufferError, TypeError, ValueError):
        # Older bindings may expose QByteArray's buffer as read-only.
        with (render_stage(profile, "video_python_bytes_copy", bytes_copied=byte_count)
              if profile is not None else nullcontext()):
            payload = bytes(source[:byte_count])
        with (render_stage(profile, "video_qbytearray_copy", bytes_copied=byte_count)
              if profile is not None else nullcontext()):
            return QByteArray(payload)
    return owned


@dataclass(frozen=True, slots=True)
class PreviewNv12Frame:
    format: QVideoFrameFormat
    planes: tuple[QByteArray, QByteArray]
    strides: tuple[int, int]
    pts_us: int
    end_pts_us: int

    @classmethod
    def copy_from(cls, frame: QVideoFrame, *, profile=None) -> PreviewNv12Frame | None:
        from PySide6.QtMultimedia import QVideoFrame, QVideoFrameFormat

        fmt = frame.surfaceFormat()
        width, height = fmt.frameWidth(), fmt.frameHeight()
        if (
            fmt.pixelFormat() != QVideoFrameFormat.PixelFormat.Format_NV12
            or width < 2 or height < 2 or width % 2 or height % 2
        ):
            return None
        with (render_stage(profile, "threaded_video_frame_map") if profile is not None else nullcontext()):
            mapped = frame.map(QVideoFrame.MapMode.ReadOnly)
        if not mapped:
            return None
        try:
            if frame.planeCount() != 2:
                return None
            y_stride, uv_stride = frame.bytesPerLine(0), frame.bytesPerLine(1)
            y_size, uv_size = y_stride * height, uv_stride * (height // 2)
            y_plane, uv_plane = frame.bits(0), frame.bits(1)
            if (
                min(y_stride, uv_stride) < width
                or y_plane is None or uv_plane is None
                or len(y_plane) < y_size or len(uv_plane) < uv_size
            ):
                return None
            with (render_stage(profile, "threaded_video_python_bytes_copy", bytes_copied=y_size + uv_size)
                  if profile is not None else nullcontext()):
                y_data, uv_data = bytes(y_plane[:y_size]), bytes(uv_plane[:uv_size])
            with (render_stage(profile, "threaded_video_qbytearray_copy", bytes_copied=y_size + uv_size)
                  if profile is not None else nullcontext()):
                planes = (QByteArray(y_data), QByteArray(uv_data))
            return cls(fmt, planes, (y_stride, uv_stride), frame.startTime(), frame.endTime())
        finally:
            with (render_stage(profile, "threaded_video_frame_unmap") if profile is not None else nullcontext()):
                frame.unmap()
