from __future__ import annotations

import pytest

pytest.importorskip("PySide6", exc_type=ImportError)

from PySide6.QtCore import QSize
from PySide6.QtGui import QRhiTextureSubresourceUploadDescription
from PySide6.QtMultimedia import QVideoFrame, QVideoFrameFormat

from iPhoto.gui.preview_frame import PreviewNv12Frame, copy_video_plane
from iPhoto.gui.preview_playback import _LatestFrame


def test_nv12_frame_copies_both_planes_and_retains_format_and_timestamps():
    fmt = QVideoFrameFormat(QSize(8, 4), QVideoFrameFormat.PixelFormat.Format_NV12)
    fmt.setColorTransfer(QVideoFrameFormat.ColorTransfer.ColorTransfer_BT709)
    frame = QVideoFrame(fmt)
    frame.setStartTime(1234)
    frame.setEndTime(5678)
    assert frame.map(QVideoFrame.MapMode.WriteOnly)
    try:
        for plane, value in ((0, b"Y"), (1, b"C")):
            data = frame.bits(plane)
            data[:] = value * len(data)
    finally:
        frame.unmap()

    copied = PreviewNv12Frame.copy_from(frame)

    assert copied is not None
    assert not frame.isMapped()
    assert frame.map(QVideoFrame.MapMode.WriteOnly)
    try:
        data = frame.bits(0)
        data[:] = b"A" * len(data)
    finally:
        frame.unmap()
    assert copied.format == fmt
    assert (copied.pts_us, copied.end_pts_us) == (1234, 5678)
    assert bytes(copied.planes[0]) == b"Y" * (4 * copied.strides[0])
    assert bytes(copied.planes[1]) == b"C" * (2 * copied.strides[1])
    upload = QRhiTextureSubresourceUploadDescription(copied.planes[0])
    expected = b"Y" * (4 * copied.strides[0])
    del copied
    assert bytes(upload.data()) == expected


def test_frame_mailbox_pins_first_frame_and_replaces_the_pending_playback_frame():
    slot = _LatestFrame[str]()
    slot.reset(1)
    assert slot.offer(1, "first", replace=False)
    assert not slot.offer(1, "later", replace=False)
    assert slot.take() == (1, "first")
    assert slot.offer(1, "current")
    assert not slot.offer(1, "latest")
    assert slot.take() == (1, "latest")
    assert slot.offer(1, "retired")
    slot.reset(2)
    assert not slot.offer(1, "late")
    assert not slot.offer(2, "next")
    assert slot.take() == (2, "next")


def test_owned_video_plane_upload_has_an_independent_buffer():
    mapped = bytearray(b"\x05\x80\x20\xc0padding")
    upload = QRhiTextureSubresourceUploadDescription(copy_video_plane(memoryview(mapped), 4))
    mapped[:4] = b"\x00" * 4
    assert bytes(upload.data()) == b"\x05\x80\x20\xc0"


def test_p010_frame_stays_on_compatibility_path():
    fmt = QVideoFrameFormat(QSize(8, 4), QVideoFrameFormat.PixelFormat.Format_P010)
    assert PreviewNv12Frame.copy_from(QVideoFrame(fmt)) is None
