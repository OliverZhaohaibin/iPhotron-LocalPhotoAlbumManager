"""Owned planes for a Windows preview frame handed from the decoder to QRhi."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from PySide6.QtCore import QByteArray

if TYPE_CHECKING:
    from PySide6.QtMultimedia import QVideoFrame, QVideoFrameFormat


def copy_video_plane(source: memoryview, byte_count: int) -> QByteArray:
    """Copy a mapped plane into upload-owned storage before the frame is unmapped."""
    owned = QByteArray()
    owned.resize(byte_count)
    try:
        with memoryview(owned) as destination:
            destination[:] = source[:byte_count]
    except (BufferError, TypeError, ValueError):
        # Older bindings may expose QByteArray's buffer as read-only.
        return QByteArray(bytes(source[:byte_count]))
    return owned


@dataclass(frozen=True, slots=True)
class PreviewNv12Frame:
    format: QVideoFrameFormat
    planes: tuple[QByteArray, QByteArray]
    strides: tuple[int, int]
    pts_us: int
    end_pts_us: int

    @classmethod
    def copy_from(cls, frame: QVideoFrame) -> PreviewNv12Frame | None:
        from PySide6.QtMultimedia import QVideoFrame, QVideoFrameFormat

        fmt = frame.surfaceFormat()
        width, height = fmt.frameWidth(), fmt.frameHeight()
        if (
            fmt.pixelFormat() != QVideoFrameFormat.PixelFormat.Format_NV12
            or width < 2 or height < 2 or width % 2 or height % 2
            or not frame.map(QVideoFrame.MapMode.ReadOnly)
        ):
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
            return cls(
                fmt,
                (QByteArray(bytes(y_plane[:y_size])), QByteArray(bytes(uv_plane[:uv_size]))),
                (y_stride, uv_stride),
                frame.startTime(),
                frame.endTime(),
            )
        finally:
            frame.unmap()
