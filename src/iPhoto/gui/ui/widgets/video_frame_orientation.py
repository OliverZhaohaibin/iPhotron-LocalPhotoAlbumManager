"""Orientation of Qt video frames and images converted from them."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from PySide6.QtGui import QImage
    from PySide6.QtMultimedia import QVideoFrameFormat


def rotation_degrees(rotation: object) -> int:
    """Convert a Qt rotation enum or integer to clockwise degrees."""
    try:
        return int(getattr(rotation, "value", rotation)) % 360
    except (TypeError, ValueError):
        return 0


def converted_frame_has_rotation(fmt: QVideoFrameFormat | None, image: QImage) -> bool:
    """Check whether a toImage() upload already includes the frame's rotation."""
    if fmt is None or image.isNull():
        return False
    width, height = fmt.frameWidth(), fmt.frameHeight()
    if width <= 0 or height <= 0:
        return False
    if width == height:
        # Qt converts using the surface format's rotation. Transposed dimensions
        # cannot establish that a square frame carried a rotation in Qt.
        return rotation_degrees(fmt.rotation()) != 0
    return image.width() == height and image.height() == width
