"""Tests for VideoArea widget (QRhiWidget-based architecture)."""

from __future__ import annotations

import gc
import os
import struct
import sys
import time
import weakref
from unittest.mock import Mock, call, patch

import pytest

pytest.importorskip("PySide6", reason="PySide6 is required for GUI tests")
pytest.importorskip("PySide6.QtMultimedia", reason="QtMultimedia is required")

from pathlib import Path

from PySide6.QtCore import QObject, QPointF, QRectF, QSize, QSizeF, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QImage, QKeyEvent, QRhiCommandBuffer, QShowEvent
from PySide6.QtMultimedia import QMediaPlayer, QPlaybackOptions, QtVideo, QVideoFrame, QVideoFrameFormat
from PySide6.QtTest import QSignalSpy
from PySide6.QtWidgets import (
    QApplication,
    QGridLayout,
    QMainWindow,
    QStackedWidget,
    QWidget,
)
from shiboken6 import isValid

from iPhoto.config import VIDEO_COMPLETE_HOLD_BACKSTEP_MS
import iPhoto.gui.ui.widgets.video_area as video_area_module
import iPhoto.gui.ui.widgets.gl_texture_manager as gl_texture_manager_module
from iPhoto.gui.ui.widgets.gl_image_viewer import GLImageViewer
from iPhoto.gui.ui.controllers.player_view_controller import PlayerViewController
from iPhoto.gui.ui.widgets.live_badge import LiveBadge
from iPhoto.gui.ui.widgets.gl_texture_manager import TextureManager
from iPhoto.gui.render_backend import selected_rhi_backend_name
from iPhoto.gui.detail_pipeline import VideoPresentationState
from iPhoto.gui.ui.widgets.video_area import VideoArea
from iPhoto.gui.ui.widgets.video_renderer_widget import (
    _CS_BT601,
    _CS_BT709,
    _CS_BT2020,
    _RANGE_FULL,
    _RANGE_LIMITED,
    _TF_HLG,
    _TF_PQ,
    _TF_SDR,
    _UBO_SIZE,
    VideoRendererWidget,
    _classify_frame_format,
    _rgba_upload_payload,
    _resolve_frame_rotation_cw,
)
from iPhoto.gui.ui.widgets.view_transform_controller import ViewTransformController


class _FakeSignal:
    """Small signal seam for the platform multimedia objects used by VideoArea."""

    def __init__(self) -> None:
        self._callbacks: list[object] = []

    def connect(self, callback, *connection_options) -> None:
        del connection_options
        self._callbacks.append(callback)

    def disconnect(self, callback) -> None:
        self._callbacks.remove(callback)

    def emit(self, *args) -> None:
        for callback in tuple(self._callbacks):
            callback(*args)

    def clear(self) -> None:
        self._callbacks.clear()


class _FakeMediaPlayer:
    """Stateful QMediaPlayer contract without loading a native media backend."""

    MediaStatus = QMediaPlayer.MediaStatus
    PlaybackState = QMediaPlayer.PlaybackState

    def __init__(self, parent=None) -> None:
        del parent
        self.positionChanged = _FakeSignal()
        self.durationChanged = _FakeSignal()
        self.playbackStateChanged = _FakeSignal()
        self.mediaStatusChanged = _FakeSignal()
        self.errorOccurred = _FakeSignal()
        self._position = 0
        self._duration = 0
        self._state = QMediaPlayer.PlaybackState.StoppedState
        self._media_status = QMediaPlayer.MediaStatus.NoMedia
        self._source = None
        self._audio_output = None
        self._video_output = None
        self.active_audio_track = 0
        self.source_probe_sizes = []
        self.setParent = Mock()
        self.deleteLater = Mock()
        self._options = QPlaybackOptions()

    def setAudioOutput(self, output) -> None:
        self._audio_output = output

    def setVideoOutput(self, output) -> None:
        self._video_output = output

    def setSource(self, source) -> None:
        self._source = source
        self.source_probe_sizes.append(self._options.probeSize())

    def playbackOptions(self) -> QPlaybackOptions:
        return QPlaybackOptions(self._options)

    def setPlaybackOptions(self, options: QPlaybackOptions) -> None:
        self._options = options

    def hasVideo(self) -> bool:
        return True

    def setActiveAudioTrack(self, track: int) -> None:
        self.active_audio_track = track

    def setPosition(self, position: int) -> None:
        self._position = int(position)

    def position(self) -> int:
        return self._position

    def duration(self) -> int:
        return self._duration

    def playbackState(self):
        return self._state

    def mediaStatus(self):
        return self._media_status

    def play(self) -> None:
        self._state = QMediaPlayer.PlaybackState.PlayingState

    def pause(self) -> None:
        self._state = QMediaPlayer.PlaybackState.PausedState

    def stop(self) -> None:
        self._state = QMediaPlayer.PlaybackState.StoppedState


class _FakeAudioOutput:
    def __init__(self, parent=None) -> None:
        del parent
        self._volume = 1.0
        self._muted = False

    def setVolume(self, volume: float) -> None:
        self._volume = float(volume)

    def volume(self) -> float:
        return self._volume

    def setMuted(self, muted: bool) -> None:
        self._muted = bool(muted)

    def isMuted(self) -> bool:
        return self._muted


class _FakeVideoSink:
    def __init__(self, parent=None) -> None:
        del parent
        self.videoFrameChanged = _FakeSignal()
        self.setParent = Mock()
        self.deleteLater = Mock()


@pytest.fixture(autouse=True)
def _isolate_platform_multimedia_backend(monkeypatch, qapp):
    """Keep VideoArea unit tests out of Linux's offscreen media plugins.

    Track every constructed area so Python signal closures cannot defer native
    QRhiWidget destruction until interpreter shutdown.
    """

    created_areas: list[VideoArea] = []
    original_init = VideoArea.__init__

    def tracked_init(area, *args, **kwargs) -> None:
        original_init(area, *args, **kwargs)
        created_areas.append(area)

    monkeypatch.setattr(VideoArea, "__init__", tracked_init)
    monkeypatch.setattr(video_area_module, "QMediaPlayer", _FakeMediaPlayer)
    monkeypatch.setattr(video_area_module, "QAudioOutput", _FakeAudioOutput)
    monkeypatch.setattr(video_area_module, "QVideoSink", _FakeVideoSink)
    try:
        yield
    finally:
        # A parent-owned area can already have been destroyed with its host.
        area_refs = [weakref.ref(area) for area in created_areas if isValid(area)]
        for area in reversed(created_areas):
            area._video_sink.videoFrameChanged.clear()
            area._player.positionChanged.clear()
            area._player.durationChanged.clear()
            area._player.playbackStateChanged.clear()
            area._player.mediaStatusChanged.clear()
            area._player.errorOccurred.clear()
            area._video_frame_handler = None
            if isValid(area):  # The host window may already have destroyed its children.
                area.close()
        if created_areas:
            del area
        created_areas.clear()
        gc.collect()
        qapp.processEvents()
        assert all(area_ref() is None for area_ref in area_refs), (
            "VideoArea unit test leaked a native widget into process teardown"
        )


def _set_rotation_180(fmt: QVideoFrameFormat) -> None:
    """Set 180° rotation in a Qt-version-compatible way."""
    rot_enum = getattr(QVideoFrameFormat, "Rotation", None)
    if rot_enum is not None and hasattr(rot_enum, "Clockwise180"):
        fmt.setRotation(rot_enum.Clockwise180)
        return

    try:
        from PySide6.QtMultimedia import QtVideo

        if hasattr(QtVideo, "Rotation") and hasattr(QtVideo.Rotation, "Clockwise180"):
            fmt.setRotation(QtVideo.Rotation.Clockwise180)
            return
    except (ModuleNotFoundError, ImportError):
        pass

    # Last-resort fallback for bindings that expose a different enum path.
    for enum_name in ("Rotated180", "Clockwise180"):
        rotation_value = getattr(fmt.rotation(), enum_name, None)
        if rotation_value is not None:
            fmt.setRotation(rotation_value)
            return

    raise RuntimeError("Could not resolve a Qt-compatible 180° rotation enum")


@pytest.fixture
def qapp():
    """Create QApplication instance for Qt tests."""
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    yield app
    gc.collect()
    app.processEvents()


# ------------------------------------------------------------------
# Frame format classification
# ------------------------------------------------------------------

class TestClassifyFrameFormat:
    """Tests for _classify_frame_format helper."""

    def test_bt709_sdr_limited(self, qapp):
        """BT.709 SDR limited-range should be classified correctly."""
        fmt = QVideoFrameFormat()
        fmt.setColorSpace(QVideoFrameFormat.ColorSpace.ColorSpace_BT709)
        fmt.setColorTransfer(QVideoFrameFormat.ColorTransfer.ColorTransfer_BT709)
        pixel, cs, tf, rng = _classify_frame_format(fmt)
        assert cs == _CS_BT709
        assert tf == _TF_SDR
        assert rng == _RANGE_LIMITED

    def test_bt2020_hlg(self, qapp):
        """BT.2020 + HLG should be classified as HDR."""
        fmt = QVideoFrameFormat()
        fmt.setColorSpace(QVideoFrameFormat.ColorSpace.ColorSpace_BT2020)
        fmt.setColorTransfer(QVideoFrameFormat.ColorTransfer.ColorTransfer_STD_B67)
        pixel, cs, tf, rng = _classify_frame_format(fmt)
        assert cs == _CS_BT2020
        assert tf == _TF_HLG

    def test_bt2020_pq(self, qapp):
        """BT.2020 + PQ (ST.2084) should be classified as HDR-10."""
        fmt = QVideoFrameFormat()
        fmt.setColorSpace(QVideoFrameFormat.ColorSpace.ColorSpace_BT2020)
        fmt.setColorTransfer(QVideoFrameFormat.ColorTransfer.ColorTransfer_ST2084)
        pixel, cs, tf, rng = _classify_frame_format(fmt)
        assert cs == _CS_BT2020
        assert tf == _TF_PQ

    def test_bt601(self, qapp):
        """BT.601 should be classified correctly."""
        fmt = QVideoFrameFormat()
        fmt.setColorSpace(QVideoFrameFormat.ColorSpace.ColorSpace_BT601)
        pixel, cs, tf, rng = _classify_frame_format(fmt)
        assert cs == _CS_BT601

    def test_full_range(self, qapp):
        """Full colour range should be classified correctly."""
        fmt = QVideoFrameFormat()
        fmt.setColorRange(QVideoFrameFormat.ColorRange.ColorRange_Full)
        pixel, cs, tf, rng = _classify_frame_format(fmt)
        assert rng == _RANGE_FULL

    def test_default_undefined(self, qapp):
        """Default/undefined format should fall back to safe defaults."""
        fmt = QVideoFrameFormat()
        pixel, cs, tf, rng = _classify_frame_format(fmt)
        assert cs == _CS_BT709
        assert tf == _TF_SDR


# ------------------------------------------------------------------
# VideoRendererWidget
# ------------------------------------------------------------------

class TestVideoRendererWidget:
    """Tests for the VideoRendererWidget class."""

    def test_initial_state(self, qapp):
        """Widget should start with no frame and an empty native size."""
        w = VideoRendererWidget()
        assert w.native_size().isEmpty()

    def test_rgba_upload_payload_detaches_bytes_and_stride(self, qapp):
        """RGBA fallback uploads should pass stable bytes to QRhi."""

        image = QImage(3, 2, QImage.Format.Format_RGB32)

        rgba_image, payload, stride = _rgba_upload_payload(image)

        assert rgba_image.format() == QImage.Format.Format_RGBA8888
        assert rgba_image.width() == 3
        assert rgba_image.height() == 2
        assert stride == rgba_image.bytesPerLine()
        assert len(payload) == rgba_image.sizeInBytes()

    def test_set_letterbox_color(self, qapp):
        """set_letterbox_color should update the stored color."""
        w = VideoRendererWidget()
        w.set_letterbox_color(QColor("#ff0000"))
        assert w._letterbox_color == QColor("#ff0000")

    def test_clear_frame(self, qapp):
        """clear_frame should reset state."""
        w = VideoRendererWidget()
        w.clear_frame()
        assert w._current_frame is None
        assert w.native_size().isEmpty()

    def test_initial_has_frame_false(self, qapp):
        """Widget should start with _has_frame == False."""
        w = VideoRendererWidget()
        assert w._has_frame is False

    def test_clear_frame_resets_has_frame(self, qapp):
        """clear_frame should set _has_frame to False so the renderer
        draws only the letterbox colour instead of stale texture data."""
        w = VideoRendererWidget()
        # Simulate having received a frame
        w._has_frame = True
        w.clear_frame()
        assert w._has_frame is False
        assert w._frame_dirty is False

    def test_set_container_rotation(self, qapp):
        """set_container_rotation should store the probed values."""
        w = VideoRendererWidget()
        w.set_container_rotation(90, 1920, 1440)
        assert w._container_rotation_cw == 90
        assert w._container_raw_w == 1920
        assert w._container_raw_h == 1440

    def test_clear_frame_resets_container_rotation(self, qapp):
        """clear_frame should also reset the container rotation state."""
        w = VideoRendererWidget()
        w.set_container_rotation(90, 1920, 1440)
        w.clear_frame()
        assert w._container_rotation_cw == 0
        assert w._container_raw_w == 0
        assert w._container_raw_h == 0

    def test_fallback_rotation_when_qt_reports_zero(self, qapp):
        """When Qt reports 0° but container has rotation, apply fallback."""
        w = VideoRendererWidget()
        w.set_container_rotation(90, 1920, 1440)

        # Create a frame with dimensions matching the raw stream (not pre-rotated)
        from PySide6.QtCore import QSize
        fmt = QVideoFrameFormat(
            QSize(1920, 1440), QVideoFrameFormat.PixelFormat.Format_RGBA8888
        )
        # Qt default rotation is 0°
        frame = QVideoFrame(fmt)
        w.update_frame(frame)

        # Container rotation 90° CW → steps = 1
        assert w._rotate90_steps == 1

    @pytest.mark.parametrize("rotation", [90, 270])
    def test_square_nv12_frame_keeps_container_rotation(self, qapp, rotation):
        renderer = VideoRendererWidget()
        fmt = QVideoFrameFormat(QSize(96, 96), QVideoFrameFormat.PixelFormat.Format_NV12)
        fmt.setRotation(type(fmt.rotation())(rotation))
        renderer.set_container_rotation(rotation, 96, 96)

        renderer.update_frame(QVideoFrame(fmt))

        assert renderer._rotate90_steps == rotation // 90

    def test_user_rotation_steps_stack_with_container_rotation(self, qapp):
        """User playback rotation should compose with container rotation metadata."""

        w = VideoRendererWidget()
        w.set_container_rotation(90, 1920, 1440)
        w.set_user_rotate90_steps(3)

        from PySide6.QtCore import QSize
        fmt = QVideoFrameFormat(
            QSize(1920, 1440), QVideoFrameFormat.PixelFormat.Format_RGBA8888
        )
        frame = QVideoFrame(fmt)
        w.update_frame(frame)

        assert w._rotate90_steps == 0
        assert w.native_size() == QSizeF(1920.0, 1440.0)

    def test_user_rotation_after_frame_release_keeps_container_rotation(self, qapp):
        """User rotation should still compose after the decoded frame is released."""

        w = VideoRendererWidget()
        w.set_container_rotation(90, 1920, 1440)

        from PySide6.QtCore import QSize
        fmt = QVideoFrameFormat(
            QSize(1920, 1440), QVideoFrameFormat.PixelFormat.Format_RGBA8888
        )
        frame = QVideoFrame(fmt)
        w.update_frame(frame)

        assert w._rotate90_steps == 1
        assert w.native_size() == QSizeF(1440.0, 1920.0)

        # render() releases _current_frame after uploading to GPU textures; the
        # next rotate command must still use the cached frame metadata.
        w._current_frame = None
        w.set_user_rotate90_steps(3)

        assert w._rotate90_steps == 0
        assert w.native_size() == QSizeF(1920.0, 1440.0)

    def test_no_double_rotation_when_prerotated(self, qapp):
        """When GStreamer pre-rotates frames, do not apply container rotation again."""
        w = VideoRendererWidget()
        w.set_container_rotation(90, 1920, 1440)

        # Frame dimensions are swapped compared to raw stream → pre-rotated
        from PySide6.QtCore import QSize
        fmt = QVideoFrameFormat(
            QSize(1440, 1920), QVideoFrameFormat.PixelFormat.Format_RGBA8888
        )
        frame = QVideoFrame(fmt)
        w.update_frame(frame)

        # Pre-rotated → no additional rotation
        assert w._rotate90_steps == 0

    def test_no_double_rotation_for_linux_180_prerotated(self, qapp, mocker):
        """Linux-specific 180° clips should not be rotated twice."""
        w = VideoRendererWidget()
        w.set_container_rotation(180, 1280, 720)

        mocker.patch("iPhoto.gui.ui.widgets.video_renderer_widget.sys.platform", "linux")
        mocker.patch.dict(
            "iPhoto.gui.ui.widgets.video_renderer_widget.os.environ",
            {"QT_MEDIA_BACKEND": "gstreamer"},
            clear=False,
        )

        from PySide6.QtCore import QSize
        fmt = QVideoFrameFormat(
            QSize(1280, 720), QVideoFrameFormat.PixelFormat.Format_RGBA8888
        )
        _set_rotation_180(fmt)
        frame = QVideoFrame(fmt)
        w.update_frame(frame)

        # Heuristic should treat this as pre-rotated.
        assert w._rotate90_steps == 0

    def test_linux_180_without_backend_hint_keeps_container_rotation(self, qapp, mocker):
        """Linux 180° streams should still rotate when no pre-rotation hint exists."""
        w = VideoRendererWidget()
        w.set_container_rotation(180, 1280, 720)

        mocker.patch("iPhoto.gui.ui.widgets.video_renderer_widget.sys.platform", "linux")
        mocker.patch.dict(
            "iPhoto.gui.ui.widgets.video_renderer_widget.os.environ",
            {},
            clear=True,
        )

        from PySide6.QtCore import QSize
        fmt = QVideoFrameFormat(
            QSize(1280, 720), QVideoFrameFormat.PixelFormat.Format_RGBA8888
        )
        _set_rotation_180(fmt)
        frame = QVideoFrame(fmt)
        w.update_frame(frame)

        # No backend hint/override -> apply container 180° correction.
        assert w._rotate90_steps == 2

    def test_linux_180_with_container_hint_skips_rotation(self, qapp, mocker):
        """Container hint should allow Linux 180° pre-rotation detection."""
        w = VideoRendererWidget()
        w.set_container_rotation(180, 1280, 720, linux_180_hint=True)

        mocker.patch("iPhoto.gui.ui.widgets.video_renderer_widget.sys.platform", "linux")
        mocker.patch.dict(
            "iPhoto.gui.ui.widgets.video_renderer_widget.os.environ",
            {},
            clear=True,
        )

        from PySide6.QtCore import QSize
        fmt = QVideoFrameFormat(
            QSize(1280, 720), QVideoFrameFormat.PixelFormat.Format_RGBA8888
        )
        _set_rotation_180(fmt)
        frame = QVideoFrame(fmt)
        w.update_frame(frame)

        assert w._rotate90_steps == 0

    def test_no_fallback_when_no_container_rotation(self, qapp):
        """When container has no rotation, steps stay at 0."""
        w = VideoRendererWidget()
        w.set_container_rotation(0, 1920, 1440)

        from PySide6.QtCore import QSize
        fmt = QVideoFrameFormat(
            QSize(1920, 1440), QVideoFrameFormat.PixelFormat.Format_RGBA8888
        )
        frame = QVideoFrame(fmt)
        w.update_frame(frame)
        assert w._rotate90_steps == 0

    def test_container_rotation_overrides_qt_rotation(self, qapp):
        """ffprobe rotation is always preferred over Qt's platform-dependent value."""
        w = VideoRendererWidget()
        # Container says 90° CW (correct for a -90° CCW display matrix).
        w.set_container_rotation(90, 1920, 1440)

        from PySide6.QtCore import QSize
        fmt = QVideoFrameFormat(
            QSize(1920, 1440), QVideoFrameFormat.PixelFormat.Format_RGBA8888
        )
        frame = QVideoFrame(fmt)
        w.update_frame(frame)

        # Container rotation (90° CW) wins → steps = 1
        assert w._rotate90_steps == 1

    def test_resolve_frame_rotation_handles_portrait_iphone_display_matrix(self, qapp):
        """Portrait iPhone clips should preserve the ffprobe-derived 90Â° rotation."""

        fmt = QVideoFrameFormat(
            QSize(1920, 1440), QVideoFrameFormat.PixelFormat.Format_RGBA8888
        )

        assert _resolve_frame_rotation_cw(
            fmt,
            container_rotation_cw=90,
            container_raw_w=1920,
            container_raw_h=1440,
        ) == 90

    def test_update_frame_sets_has_frame(self, qapp):
        """update_frame should set _has_frame to True when a valid frame arrives."""
        w = VideoRendererWidget()
        assert w._has_frame is False

        from PySide6.QtCore import QSize
        fmt = QVideoFrameFormat(
            QSize(320, 240), QVideoFrameFormat.PixelFormat.Format_RGBA8888
        )
        frame = QVideoFrame(fmt)
        w.update_frame(frame)
        assert w._has_frame is True

    def test_update_frame_ignores_invalid(self, qapp):
        """update_frame should leave _has_frame unchanged for invalid frames."""
        w = VideoRendererWidget()
        assert w._has_frame is False
        w.update_frame(None)
        assert w._has_frame is False

    def test_clear_frame_resets_texture_formats(self, qapp):
        """clear_frame should reset the tracked Y/UV texture formats so
        that switching between NV12 (8-bit R8) and P010 (10-bit R16) at the
        same resolution forces texture recreation."""
        w = VideoRendererWidget()
        # Simulate having uploaded an NV12 frame (sets tracked formats)
        from PySide6.QtGui import QRhiTexture

        w._tex_y_fmt = QRhiTexture.Format.R8
        w._tex_uv_fmt = QRhiTexture.Format.RG8
        w.clear_frame()
        assert w._tex_y_fmt is None
        assert w._tex_uv_fmt is None

    def test_initial_texture_formats_are_none(self, qapp):
        """Texture format tracking should start as None so the first video
        always creates textures with the correct format."""
        w = VideoRendererWidget()
        assert w._tex_y_fmt is None
        assert w._tex_uv_fmt is None

    def test_submission_signals_wait_for_qrhi_frame_submitted(self, qapp, mocker):
        """Recorded draws must not acknowledge presentation before composition."""

        w = VideoRendererWidget()
        first_ready = mocker.Mock()
        video_presented = mocker.Mock()
        w.firstFrameReady.connect(first_ready)
        w.videoFramePresented.connect(video_presented)

        w._queue_first_frame_ready()
        w._rendered_content_identity = (5, 7, 1)

        first_ready.assert_not_called()
        video_presented.assert_not_called()

        w._on_frame_submitted()

        first_ready.assert_called_once_with()
        video_presented.assert_called_once_with(5, 7)

    def test_clear_compositions_cannot_delay_a_later_video_acknowledgement(
        self,
        qapp,
        mocker,
    ):
        w = VideoRendererWidget()
        video_presented = mocker.Mock()
        w.videoFramePresented.connect(video_presented)

        for _ in range(20):
            w._rendered_content_identity = None
            w._on_frame_submitted()
        video_presented.assert_not_called()

        w._rendered_content_identity = (8, 13, 21)
        w._on_frame_submitted()
        video_presented.assert_called_once_with(8, 13)

    def test_replayed_serial_gets_a_new_composition_acknowledgement(self, qapp, mocker):
        w = VideoRendererWidget()
        video_presented = mocker.Mock()
        w.videoFramePresented.connect(video_presented)
        w._last_composed_content_identity = (8, 13, 1)
        w._rendered_content_identity = (8, 13, 2)

        w._on_frame_submitted()

        video_presented.assert_called_once_with(8, 13)

    def test_release_resources_destroys_owned_qrhi_objects(self, qapp, mocker):
        """Every object created from the old QRhi is destroyed and invalidated."""

        w = VideoRendererWidget()
        resources = {}
        for name in (
            "_pipeline",
            "_srb",
            "_tex_y",
            "_tex_uv",
            "_tex_rgba",
            "_sampler",
            "_ubuf",
            "_vbuf",
        ):
            resources[name] = mocker.Mock()
            setattr(w, name, resources[name])
        invalidated = mocker.Mock()
        w.renderResourcesInvalidated.connect(invalidated)
        w._initialized = True
        w._first_render_done = True
        w._rendered_content_identity = (1, 11, 1)
        w._last_composed_content_identity = (1, 10, 0)

        w.releaseResources()

        for name, resource in resources.items():
            resource.destroy.assert_called_once_with()
        assert getattr(w, name) is None
        assert w._initialized is False
        assert w._first_render_done is False
        assert w._rendered_content_identity is None
        assert w._last_composed_content_identity is None
        invalidated.assert_called_once_with()

    @pytest.mark.gpu
    @pytest.mark.windows_compositor
    def test_visible_qrhi_submission_releases_cover_contract(self, qapp):
        """Exercise the real QRhiWidget render -> composition submission order."""

        if sys.platform != "win32":
            pytest.skip("requires a visible Windows compositor integration runner")
        if QApplication.platformName().lower() in {"offscreen", "minimal"}:
            pytest.skip("requires a visible platform QRhi compositor")

        host = QWidget()
        layout = QGridLayout(host)
        layout.setContentsMargins(0, 0, 0, 0)
        renderer = VideoRendererWidget(host)
        cover = QWidget(host)
        cover.setAutoFillBackground(True)
        layout.addWidget(renderer, 0, 0)
        layout.addWidget(cover, 0, 0)
        cover.raise_()
        failures = []
        cover_visible_at_submission = []
        waiting_for_second_submission = False

        def _release_cover() -> None:
            nonlocal waiting_for_second_submission
            cover_visible_at_submission.append(cover.isVisible())
            if sys.platform != "win32":
                cover.hide()
                return

            def _arm_second_submission() -> None:
                nonlocal waiting_for_second_submission
                waiting_for_second_submission = True
                renderer.update()

            QTimer.singleShot(0, _arm_second_submission)

        def _on_composed() -> None:
            nonlocal waiting_for_second_submission
            if not waiting_for_second_submission:
                return
            waiting_for_second_submission = False
            cover_visible_at_submission.append(cover.isVisible())
            cover.hide()

        renderer.renderFailed.connect(lambda: failures.append(True))
        renderer.firstFrameReady.connect(_release_cover)
        renderer.frameSubmitted.connect(_on_composed)

        host.resize(320, 180)
        host.show()
        cover.raise_()
        assert cover.isVisible()
        renderer.update()
        qapp.processEvents()

        deadline = time.monotonic() + 5.0
        while cover.isVisible() and not failures and time.monotonic() < deadline:
            qapp.processEvents()
            time.sleep(0.005)

        cover_released = not cover.isVisible()
        host.close()
        if failures:
            pytest.fail("visible platform could not create a QRhi for the contract test")
        expected_visibility = [True, True] if sys.platform == "win32" else [True]
        assert cover_visible_at_submission == expected_visibility
        assert cover_released

    @pytest.mark.gpu
    @pytest.mark.windows_compositor
    @pytest.mark.parametrize("surface_kind", ("native", "adjusted"))
    def test_visible_windows_video_transition_never_exposes_previous_frame(
        self,
        qapp,
        surface_kind,
        mocker,
    ):
        if sys.platform != "win32":
            pytest.skip("requires a visible Windows compositor integration runner")
        if QApplication.platformName().lower() in {"offscreen", "minimal"}:
            pytest.skip("requires a visible platform QRhi compositor")

        host = QWidget()
        layout = QGridLayout(host)
        layout.setContentsMargins(0, 0, 0, 0)
        player_stack = QStackedWidget(host)
        placeholder = QWidget(player_stack)
        image_viewer = GLImageViewer(player_stack)
        video_area = VideoArea(player_stack)
        player_stack.addWidget(placeholder)
        player_stack.addWidget(image_viewer)
        player_stack.addWidget(video_area)
        player_stack.setCurrentWidget(video_area)
        live_badge = LiveBadge(host)
        controller = PlayerViewController(
            player_stack,
            image_viewer,
            video_area,
            placeholder,
            live_badge,
        )
        mocker.patch.object(video_area._player, "setSource")
        layout.addWidget(player_stack, 0, 0)
        host.resize(320, 180)
        host.show()
        qapp.processEvents()

        def wait_for(spy: QSignalSpy, count: int) -> None:
            deadline = time.monotonic() + 5.0
            while spy.count() < count and time.monotonic() < deadline:
                qapp.processEvents()
                time.sleep(0.005)
            assert spy.count() >= count

        def center_pixel():
            screen = qapp.primaryScreen()
            assert screen is not None
            image = screen.grabWindow(int(host.winId())).toImage()
            assert not image.isNull()
            return image.pixelColor(image.width() // 2, image.height() // 2)

        def submit_color(color: int, content_serial: int) -> None:
            image = QImage(320, 180, QImage.Format.Format_RGBA8888)
            # The integer fill overload writes native bytes into the RGBA buffer.
            image.fill(QColor.fromRgba(color))
            frame = QVideoFrame(image)
            video_area._submit_video_frame_to_surface(
                frame,
                video_area.video_view(),
                content_serial=content_serial,
            )

        def commit_state(generation: int, adjusted: bool) -> None:
            assert video_area.commit_presentation(
                VideoPresentationState(
                    generation,
                    {},
                    None,
                    adjusted,
                    0,
                    0,
                    0,
                    False,
                )
            )

        video_area.begin_load(Path("/fake/video-a.mov"), 1)
        commit_state(1, surface_kind == "adjusted")
        qapp.processEvents()
        surface = video_area.video_view()
        presented = QSignalSpy(surface.videoFramePresented)
        composed = QSignalSpy(surface.frameSubmitted)
        force_upload_failure = os.environ.get(
            "IPHOTO_WINDOWS_COMPOSITOR_FORCE_UPLOAD_FAILURE",
            "",
        ).strip().lower() in {"1", "true", "yes", "on"}
        failure_budget = {"remaining": 0}
        if force_upload_failure and surface_kind == "native":
            real_upload = surface._upload_frame

            def fail_native_upload_once(*args, **kwargs):
                if failure_budget["remaining"] > 0:
                    failure_budget["remaining"] -= 1
                    return False
                return real_upload(*args, **kwargs)

            mocker.patch.object(surface, "_upload_frame", side_effect=fail_native_upload_once)
        elif force_upload_failure:
            real_upload = surface._renderer.upload_video_frame

            def fail_adjusted_upload_once(*args, **kwargs):
                if failure_budget["remaining"] > 0:
                    failure_budget["remaining"] -= 1
                    raise RuntimeError("forced compositor upload failure")
                return real_upload(*args, **kwargs)

            mocker.patch.object(
                surface._renderer,
                "upload_video_frame",
                side_effect=fail_adjusted_upload_once,
            )
        submit_color(0xFFFF0000, 1)
        wait_for(presented, 1)
        red_pixel = center_pixel()
        assert red_pixel.red() > red_pixel.blue()
        cycles = max(
            1,
            min(100, int(os.environ.get("IPHOTO_WINDOWS_COMPOSITOR_CYCLES", "1"))),
        )
        for index in range(cycles):
            request_generation = index + 2
            video_area.begin_load(
                Path(f"/fake/video-{request_generation}.mov"),
                request_generation,
            )
            composed_before = composed.count()
            controller.begin_video_transition(
                request_generation,
                interactive_when_ready=True,
            )
            commit_state(request_generation, surface_kind == "adjusted")
            assert video_area.video_view() is surface
            wait_for(composed, composed_before + 1)
            transition_pixel = center_pixel()
            expected_background = surface._transition_clear_color()
            assert transition_pixel.alpha() == 255
            assert abs(transition_pixel.red() - expected_background.red()) <= 20
            assert abs(transition_pixel.green() - expected_background.green()) <= 20
            assert abs(transition_pixel.blue() - expected_background.blue()) <= 20

            next_is_blue = index % 2 == 0
            failed_upload_composed_before = composed.count()
            if force_upload_failure:
                failure_budget["remaining"] = 1
            submit_color(0xFF0000FF if next_is_blue else 0xFFFF0000, 1)
            if force_upload_failure:
                wait_for(composed, failed_upload_composed_before + 1)
                failed_upload_pixel = center_pixel()
                expected_background = surface._transition_clear_color()
                assert failed_upload_pixel.alpha() == 255
                assert abs(failed_upload_pixel.red() - expected_background.red()) <= 20
                assert abs(failed_upload_pixel.green() - expected_background.green()) <= 20
                assert abs(failed_upload_pixel.blue() - expected_background.blue()) <= 20
                surface.update()
            wait_for(presented, index + 2)
            presented_pixel = center_pixel()
            if next_is_blue:
                assert presented_pixel.blue() > presented_pixel.red()
            else:
                assert presented_pixel.red() > presented_pixel.blue()
        controller.shutdown(timeout_ms=500)
        host.close()

    def test_transparent_rounded_clip_toggles_widget_attributes(self, qapp):
        """Preview clipping should switch the renderer into transparent output mode."""
        w = VideoRendererWidget()

        w.set_transparent_rounded_clip(14.5)

        assert w._transparent_rounded_clip_enabled is True
        assert w._rounded_clip_radius == pytest.approx(14.5)
        assert w.testAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        assert not w.testAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent)
        assert w.testAttribute(Qt.WidgetAttribute.WA_NoSystemBackground)
        assert w.testAttribute(Qt.WidgetAttribute.WA_AlwaysStackOnTop)

        w.set_transparent_rounded_clip(0.0)

        assert w._transparent_rounded_clip_enabled is False
        assert w._rounded_clip_radius == pytest.approx(0.0)
        assert not w.testAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        assert w.testAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent)
        assert not w.testAttribute(Qt.WidgetAttribute.WA_NoSystemBackground)
        assert not w.testAttribute(Qt.WidgetAttribute.WA_AlwaysStackOnTop)

    def test_uniform_buffer_includes_transparent_clip_values(self, qapp):
        """Rounded preview clip uniforms should be packed after existing renderer data."""
        w = VideoRendererWidget()
        w.set_transparent_rounded_clip(12.0)
        ru = Mock()

        w._update_uniforms(ru, QSize(320, 180))

        _, offset, size, data = ru.updateDynamicBuffer.call_args.args
        assert offset == 0
        assert size == _UBO_SIZE
        assert len(data) == _UBO_SIZE

        unpacked = struct.unpack("iiii4f4fiiii4f", data)
        assert unpacked[-4] == pytest.approx(320.0)
        assert unpacked[-3] == pytest.approx(180.0)
        assert unpacked[-2] == pytest.approx(12.0 * w.devicePixelRatioF())
        assert unpacked[-1] == pytest.approx(0.0)


# ------------------------------------------------------------------
# VideoArea – construction & public API
# ------------------------------------------------------------------

class TestVideoArea:
    """Tests for the VideoArea widget."""

    def test_construction(self, qapp):
        """VideoArea should construct without errors."""
        va = VideoArea()
        assert va._renderer is not None
        assert isinstance(va._renderer, VideoRendererWidget)
        assert isinstance(va._player, _FakeMediaPlayer)
        assert isinstance(va._audio_output, _FakeAudioOutput)
        assert isinstance(va._video_sink, _FakeVideoSink)

    def test_renderer_is_child(self, qapp):
        """The renderer should live inside VideoArea's surface stack."""
        va = VideoArea()
        assert va._renderer.parent() is va._surface_stack
        assert va._surface_stack.parent() is va

    def test_staged_runtime_preserves_surface_hierarchy(self, qapp):
        """Completing playback must not move either prepared QRhi widget."""

        main_window = QMainWindow()
        host = QWidget(main_window)
        main_window.setCentralWidget(host)
        va = VideoArea(host, staged=True)
        va._test_main_window = main_window
        surfaces = (va.renderer, va.edit_viewer)
        parents_before = tuple(surface.parent() for surface in surfaces)
        windows_before = tuple(surface.window() for surface in surfaces)

        assert va._runtime_ready is False
        va.complete_runtime()
        player = va._player
        va.complete_runtime()

        assert va._runtime_ready is True
        assert va._player is player
        assert tuple(surface.parent() for surface in surfaces) == parents_before
        assert tuple(surface.window() for surface in surfaces) == windows_before
        assert all(surface.window() is main_window for surface in surfaces)

    def test_staged_detail_preserves_all_three_surface_parents(self, qapp):
        """Detail completion adds chrome without reparenting native surfaces."""

        from iPhoto.gui.ui.widgets.detail_page import DetailPageWidget

        main_window = QMainWindow()
        stack = QStackedWidget(main_window)
        main_window.setCentralWidget(stack)
        detail = DetailPageWidget(main_window, parent=stack, staged=True)
        stack.addWidget(detail)
        surfaces = detail.native_surfaces()
        parents_before = tuple(surface.parent() for surface in surfaces)
        windows_before = tuple(surface.window() for surface in surfaces)

        assert all(not surface.isWindow() for surface in surfaces)
        assert all(surface.window() is main_window for surface in surfaces)
        detail.complete_feature()
        detail.complete_feature()

        assert tuple(surface.parent() for surface in surfaces) == parents_before
        assert tuple(surface.window() for surface in surfaces) == windows_before

    def test_has_video_sink(self, qapp):
        """VideoArea should use QVideoSink, not QGraphicsVideoItem."""
        va = VideoArea()
        assert va._video_sink is not None

    def test_renderer_uses_platform_qrhi_api(self, qapp):
        """VideoRendererWidget must use the same selected QRhi backend as GLImageViewer."""
        va = VideoArea()
        assert va._renderer.render_backend_name() == selected_rhi_backend_name()

    def test_native_renderer_transition_is_generation_bound(self, qapp):
        renderer = VideoRendererWidget()

        renderer.begin_presentation_transition(4)

        assert renderer.presentation_transition_active(3) is False
        assert renderer.presentation_transition_active(4) is True
        assert renderer.complete_presentation_transition(3) is False
        assert renderer._presentation_suppressed_generation == 4
        assert renderer.complete_presentation_transition(4) is True

    def test_native_renderer_suppression_clears_without_drawing(self):
        renderer = Mock()
        renderer._initialized = True
        renderer._presentation_suppressed_generation = 5
        renderer._has_frame = True
        retained_frame = object()
        renderer._current_frame = retained_frame
        renderer.rhi.return_value = Mock()
        target = Mock()
        target.pixelSize.return_value = QSize(320, 240)
        renderer.renderTarget.return_value = target
        command_buffer = Mock()

        VideoRendererWidget.render(renderer, command_buffer)

        command_buffer.beginPass.assert_called_once()
        command_buffer.setGraphicsPipeline.assert_not_called()
        command_buffer.draw.assert_not_called()
        assert renderer._current_frame is retained_frame
        assert renderer._has_frame is True
        assert renderer._rendered_content_identity is None

    def test_native_suppressed_upload_failure_keeps_frame_and_does_not_draw(self):
        renderer = Mock()
        renderer._initialized = True
        renderer._presentation_suppressed_generation = 6
        renderer._has_frame = True
        renderer._frame_dirty = True
        renderer._frame_content_generation = 6
        renderer._frame_content_serial = 2
        renderer._frame_content_revision = 1
        renderer._frame_presentation_pending = True
        retained_frame = object()
        renderer._current_frame = retained_frame
        renderer.rhi.return_value = Mock()
        renderer._upload_frame.return_value = False
        target = Mock()
        target.pixelSize.return_value = QSize(320, 240)
        renderer.renderTarget.return_value = target
        command_buffer = Mock()

        VideoRendererWidget.render(renderer, command_buffer)

        command_buffer.draw.assert_not_called()
        renderer.complete_presentation_transition.assert_not_called()
        assert renderer._frame_dirty is True
        assert renderer._current_frame is retained_frame
        assert renderer._presentation_suppressed_generation == 6
        assert renderer._rendered_content_identity is None

    def test_native_suppressed_upload_success_draws_before_resuming(self):
        renderer = Mock()
        renderer._initialized = True
        renderer._presentation_suppressed_generation = 7
        renderer._has_frame = True
        renderer._frame_dirty = True
        renderer._frame_content_generation = 7
        renderer._frame_content_serial = 3
        renderer._frame_content_revision = 2
        renderer._frame_presentation_pending = True
        renderer._current_frame = object()
        renderer.rhi.return_value = Mock()
        renderer._upload_frame.return_value = True
        target = Mock()
        target.pixelSize.return_value = QSize(320, 240)
        renderer.renderTarget.return_value = target
        command_buffer = Mock()

        VideoRendererWidget.render(renderer, command_buffer)

        renderer._upload_frame.assert_called_once()
        command_buffer.resourceUpdate.assert_called_once()
        command_buffer.draw.assert_called_once_with(6)
        renderer.complete_presentation_transition.assert_called_once_with(7)
        assert renderer._frame_dirty is False
        assert renderer._current_frame is None
        assert renderer._rendered_content_identity == (7, 3, 2)

    def test_native_suppressed_draw_failure_keeps_retryable_frame(self):
        renderer = Mock()
        renderer._initialized = True
        renderer._presentation_suppressed_generation = 8
        renderer._has_frame = True
        renderer._frame_dirty = True
        renderer._frame_content_generation = 8
        renderer._current_frame = object()
        renderer.rhi.return_value = Mock()
        renderer._upload_frame.return_value = True
        target = Mock()
        target.pixelSize.return_value = QSize(320, 240)
        renderer.renderTarget.return_value = target
        command_buffer = Mock()
        command_buffer.draw.side_effect = RuntimeError("draw failed")

        with pytest.raises(RuntimeError, match="draw failed"):
            VideoRendererWidget.render(renderer, command_buffer)

        renderer.complete_presentation_transition.assert_not_called()
        assert renderer._frame_dirty is True
        assert renderer._current_frame is not None
        assert renderer._presentation_suppressed_generation == 8

    def test_begin_load_suppresses_both_video_surfaces(self, qapp, mocker):
        va = VideoArea()
        native_suppress = mocker.patch.object(
            va._renderer,
            "begin_presentation_transition",
        )
        adjusted_suppress = mocker.patch.object(
            va._edit_viewer,
            "begin_presentation_transition",
        )
        expected_generation = va._media_generation + 1

        actual_generation = va.begin_load(Path("/fake/transition.mov"), 20)

        assert actual_generation == expected_generation
        native_suppress.assert_called_once_with(expected_generation)
        adjusted_suppress.assert_called_once_with(expected_generation)

    @pytest.mark.parametrize("target_kind", ("native", "adjusted"))
    def test_suppressed_surface_switch_requests_target_blank(
        self,
        qapp,
        mocker,
        target_kind,
    ):
        va = VideoArea()
        va._media_generation = 12
        va._detail_request_generation = 22
        va._current_duration_ms = 0
        mocker.patch.object(va._edit_viewer, "set_adjustments")
        if target_kind == "native":
            va._adjusted_preview_enabled = True
            va._surface_stack.setCurrentWidget(va._edit_viewer)
            target_surface = va._renderer
        else:
            va._adjusted_preview_enabled = False
            va._surface_stack.setCurrentWidget(va._renderer)
            target_surface = va._edit_viewer
        target_surface.begin_presentation_transition(12)
        update = mocker.patch.object(target_surface, "update")
        emit = mocker.patch(
            "iPhoto.gui.ui.widgets.video_area.emit_detail_event"
        )

        va.set_adjusted_preview_enabled(target_kind == "adjusted")

        assert va.video_view() is target_surface
        update.assert_called_once_with()
        emit.assert_any_call(
            "video_surface_blank_requested",
            generation=22,
            media_generation=12,
            reason="surface_switch",
            surface=target_kind,
        )

    def test_completed_surface_switch_does_not_request_blank(self, qapp, mocker):
        va = VideoArea()
        va._media_generation = 13
        va._current_duration_ms = 0
        mocker.patch.object(va._edit_viewer, "set_adjustments")
        update = mocker.patch.object(va._edit_viewer, "update")

        va.set_adjusted_preview_enabled(True)

        assert va.video_view() is va._edit_viewer
        update.assert_not_called()

    def test_opaque_widget_attributes(self, qapp):
        """VideoArea and renderer must block WA_TranslucentBackground cascade."""
        va = VideoArea()
        assert not va.testAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        assert va.testAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent)
        assert not va._renderer.testAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        assert va._renderer.testAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent)

    def test_transparent_preview_configures_both_video_surfaces(self, qapp, mocker):
        """Long-press transparent rounding must apply to adjusted and plain video paths."""
        va = VideoArea()
        renderer_clip = mocker.patch.object(va._renderer, "set_transparent_rounded_clip")
        edit_clip = mocker.patch.object(va._edit_viewer, "set_transparent_rounded_clip")

        va.set_transparent_preview_enabled(True, corner_radius=18.0)

        assert va.testAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        assert not va.testAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent)
        assert va._surface_stack.testAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        assert va._surface_stack.testAttribute(Qt.WidgetAttribute.WA_AlwaysStackOnTop)
        renderer_clip.assert_called_once_with(18.0)
        edit_clip.assert_called_once_with(18.0)

        va.set_transparent_preview_enabled(False, corner_radius=18.0)

        assert not va.testAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        assert va.testAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent)
        assert not va._surface_stack.testAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        assert not va._surface_stack.testAttribute(Qt.WidgetAttribute.WA_AlwaysStackOnTop)
        assert renderer_clip.call_args_list == [call(18.0), call(0.0)]
        assert edit_clip.call_args_list == [call(18.0), call(0.0)]

    def test_surface_color_updates_letterbox(self, qapp):
        """set_surface_color should update the renderer's letterbox color."""
        va = VideoArea()
        va.set_surface_color("#abcdef")
        assert va._renderer._letterbox_color == QColor("#abcdef")
        assert va._default_surface_color == "#abcdef"

    def test_immersive_background(self, qapp):
        """set_immersive_background should toggle between black and theme."""
        va = VideoArea()
        va.set_surface_color("#f0f0f0")

        va.set_immersive_background(True)
        assert va._renderer._letterbox_color == QColor("#000000")

        va.set_surface_color("#d0d1d2")
        assert va._renderer._letterbox_color == QColor("#000000")
        assert va._edit_viewer._fullscreen_handler.backdrop_color == QColor("#000000")
        assert "background-color: #000000" in va.styleSheet()
        assert va._default_surface_color == "#d0d1d2"

        va.set_immersive_background(False)
        assert va._renderer._letterbox_color == QColor("#d0d1d2")
        assert va._edit_viewer._fullscreen_handler.backdrop_color == QColor("#d0d1d2")
        assert "background-color: #d0d1d2" in va.styleSheet()

    def test_video_view_returns_renderer(self, qapp):
        """video_view() should return the VideoRendererWidget."""
        va = VideoArea()
        assert va.video_view() is va._renderer

    def test_video_viewport_returns_renderer(self, qapp):
        """video_viewport() should return the VideoRendererWidget."""
        va = VideoArea()
        assert va.video_viewport() is va._renderer

    def test_viewport_relayout_routes_to_adjusted_video_viewer(self, qapp, mocker):
        """Cropped video relayout should use the shared crop-aware viewer."""
        va = VideoArea()
        request_relayout = mocker.patch.object(
            va._edit_viewer,
            "request_viewport_relayout",
        )
        renderer_update = mocker.patch.object(va._renderer, "update")
        va._adjusted_preview_enabled = True

        va.request_viewport_relayout()

        request_relayout.assert_called_once_with()
        renderer_update.assert_not_called()

    def test_reset_relayout_resets_direct_video_renderer(self, qapp, mocker):
        """Unadjusted playback should restore its native fit on fullscreen exit."""
        va = VideoArea()
        va._renderer._zoom_factor = 1.0
        renderer_update = mocker.patch.object(va._renderer, "update")
        edit_request = mocker.patch.object(
            va._edit_viewer,
            "request_viewport_relayout",
        )
        va._adjusted_preview_enabled = False

        va._renderer.reset_zoom()
        renderer_update.assert_not_called()

        va.request_viewport_relayout(reset_view=True)

        renderer_update.assert_called_once_with()
        edit_request.assert_not_called()

    def test_playback_preview_keeps_crop_framing_disabled(self, qapp):
        """Playback should avoid edit-style crop zooming by default."""
        va = VideoArea()
        assert va.edit_viewer.crop_framing_enabled() is False

    def test_edit_mode_enables_crop_framing_for_adjusted_preview(self, qapp):
        """Edit mode should opt into crop framing on the shared GL preview."""
        va = VideoArea()

        va.set_edit_mode_active(True)
        assert va.edit_viewer.crop_framing_enabled() is True
        assert va.adjusted_preview_enabled() is True
        assert va.edit_viewer.crop_center_zoom_strength() == pytest.approx(0.5)

        va.set_edit_mode_active(False)
        assert va.edit_viewer.crop_framing_enabled() is False
        assert va.edit_viewer.crop_center_zoom_strength() == pytest.approx(1.0)

    def test_player_bar_accessible(self, qapp):
        """player_bar property should return the PlayerBar instance."""
        va = VideoArea()
        assert va.player_bar is va._player_bar

    def test_show_event_calls_update_bar_geometry(self, qapp, mocker):
        """showEvent should call _update_bar_geometry."""
        va = VideoArea()
        mock_update = mocker.patch.object(va, '_update_bar_geometry')
        show_event = QShowEvent()
        va.showEvent(show_event)
        mock_update.assert_called_once()

    def test_show_event_calls_super(self, qapp, mocker):
        """showEvent should call the parent class's showEvent."""
        va = VideoArea()
        mock_super_show = mocker.patch('PySide6.QtWidgets.QWidget.showEvent')
        show_event = QShowEvent()
        va.showEvent(show_event)
        mock_super_show.assert_called_once_with(show_event)

    def test_end_of_media_backsteps_and_pauses(self, qapp, mocker):
        """When EndOfMedia fires, the player should backstep and pause."""
        va = VideoArea()
        va._end_detection_armed_media_generation = va._media_generation

        mocker.patch.object(va._player, "duration", return_value=5000)
        mocker.patch.object(va._player, "position", return_value=5000)
        mock_set_pos = mocker.patch.object(va._player, "setPosition")
        mock_pause = mocker.patch.object(va._player, "pause")

        va._on_media_status_changed(QMediaPlayer.MediaStatus.EndOfMedia)

        mock_set_pos.assert_called_once_with(5000 - VIDEO_COMPLETE_HOLD_BACKSTEP_MS)
        mock_pause.assert_called_once()

    def test_play_restarts_when_paused_on_end_hold_frame(self, qapp, mocker):
        """Pressing play after auto-pause at the end should restart from 0."""
        va = VideoArea()

        mocker.patch.object(va._player, "duration", return_value=5000)
        mocker.patch.object(
            va._player,
            "position",
            return_value=5000 - VIDEO_COMPLETE_HOLD_BACKSTEP_MS,
        )
        mocker.patch.object(
            va._player,
            "playbackState",
            return_value=QMediaPlayer.PlaybackState.PausedState,
        )
        mock_set_pos = mocker.patch.object(va._player, "setPosition")
        mock_play = mocker.patch.object(va._player, "play")

        va.play()

        mock_set_pos.assert_called_once_with(0)
        mock_play.assert_called_once()

    def test_trim_out_pause_arms_restart_from_trim_in(self, qapp, mocker):
        """Auto-pausing at the trim out-point should arm replay from trim in."""

        va = VideoArea()
        va._trim_in_ms = 1200
        va._trim_out_ms = 4200
        va._detail_request_generation = 7
        va._current_source = Path("/fake/live.mov")
        va._media_generation = 9
        va._end_detection_armed_media_generation = 9

        mock_pause = mocker.patch.object(va._player, "pause")
        mock_set_pos = mocker.patch.object(va._player, "setPosition")
        mock_show_controls = mocker.patch.object(va, "show_controls")
        finished_spy = mocker.Mock()
        va.playbackFinished.connect(finished_spy)

        va._on_position_changed(4200)
        va._on_position_changed(4200)

        mock_pause.assert_called_once()
        mock_set_pos.assert_called_once_with(4200 - VIDEO_COMPLETE_HOLD_BACKSTEP_MS)
        mock_show_controls.assert_called_once()
        finished_spy.assert_called_once_with(7, Path("/fake/live.mov"), 9)
        assert va._restart_from_trim_in_on_play is True

    def test_trim_out_hold_keeps_timeline_cursor_at_out_point(self, qapp) -> None:
        """The playhead should stay at trim-out instead of visibly stepping back."""

        va = VideoArea()
        va._trim_in_ms = 1200
        va._trim_out_ms = 4200
        va._end_detection_armed_media_generation = va._media_generation
        position_spy = Mock()
        va.positionChanged.connect(position_spy)

        with patch.object(va._player, "pause"), patch.object(
            va._player,
            "setPosition",
        ) as mock_set_pos, patch.object(
            va._player_bar,
            "set_position",
        ) as mock_bar_pos, patch.object(
            va,
            "show_controls",
        ):
            va._on_position_changed(4200)
            va._on_position_changed(4200 - VIDEO_COMPLETE_HOLD_BACKSTEP_MS)

        assert mock_set_pos.call_args_list == [
            call(4200 - VIDEO_COMPLETE_HOLD_BACKSTEP_MS),
        ]
        assert mock_bar_pos.call_args_list == [
            call(4200),
            call(4200),
        ]
        assert position_spy.call_args_list == [
            call(4200),
            call(4200),
        ]

    def test_play_restarts_from_trim_in_after_trim_out_hold(self, qapp, mocker):
        """Pressing play after trimming stopped playback should restart at trim in."""

        va = VideoArea()
        va._trim_in_ms = 1200
        va._trim_out_ms = 4200
        va._restart_from_trim_in_on_play = True

        mocker.patch.object(va._player, "duration", return_value=5000)
        mocker.patch.object(va._player, "position", return_value=4200 - VIDEO_COMPLETE_HOLD_BACKSTEP_MS)
        mock_set_pos = mocker.patch.object(va._player, "setPosition")
        mock_play = mocker.patch.object(va._player, "play")

        va.play()

        mock_set_pos.assert_called_once_with(1200)
        mock_play.assert_called_once()
        assert va._restart_from_trim_in_on_play is False

    def test_set_trim_range_updates_display_immediately_when_position_is_clamped(self, qapp) -> None:
        """Changing trim should immediately move the visible playhead into range."""

        va = VideoArea()
        va._current_duration_ms = 5000
        position_spy = Mock()
        va.positionChanged.connect(position_spy)

        with patch.object(va._player, "position", return_value=4300), patch.object(
            va._player,
            "setPosition",
        ) as mock_set_pos, patch.object(
            va._player_bar,
            "set_position",
        ) as mock_bar_pos:
            va.set_trim_range_ms(1200, 4200)

        mock_set_pos.assert_called_once_with(4200)
        mock_bar_pos.assert_called_once_with(4200)
        assert position_spy.call_args_list == [
            call(4200),
        ]

    def test_end_of_media_hold_keeps_timeline_cursor_at_duration(self, qapp) -> None:
        """The playhead should remain at the duration marker after EndOfMedia."""

        va = VideoArea()
        va._end_detection_armed_media_generation = va._media_generation
        position_spy = Mock()
        va.positionChanged.connect(position_spy)

        with patch.object(va._player, "duration", return_value=5000), patch.object(
            va._player,
            "position",
            return_value=5000,
        ), patch.object(
            va._player,
            "pause",
        ), patch.object(
            va._player,
            "setPosition",
        ) as mock_set_pos, patch.object(
            va._player_bar,
            "set_position",
        ) as mock_bar_pos, patch.object(
            va,
            "show_controls",
        ):
            va._on_media_status_changed(QMediaPlayer.MediaStatus.EndOfMedia)
            va._on_position_changed(5000 - VIDEO_COMPLETE_HOLD_BACKSTEP_MS)

        assert mock_set_pos.call_args_list == [
            call(5000 - VIDEO_COMPLETE_HOLD_BACKSTEP_MS),
        ]
        assert mock_bar_pos.call_args_list == [
            call(5000),
            call(5000),
        ]
        assert position_spy.call_args_list == [
            call(5000),
            call(5000),
        ]

    def test_stale_bound_end_callbacks_are_rejected_after_new_first_frame(
        self,
        qapp,
        mocker,
    ) -> None:
        """Late callbacks retain A's media generation after B is presented."""

        va = VideoArea()
        va.begin_load(Path("/fake/a.mov"), 21)
        stale_position_handler = va._position_changed_handler
        stale_status_handler = va._media_status_changed_handler

        media_generation_b = va.begin_load(Path("/fake/b.mov"), 23)
        va._trim_in_ms = 0
        va._trim_out_ms = 5000
        va._player._duration = 5000
        va._player._position = 0
        va._player._media_status = QMediaPlayer.MediaStatus.LoadedMedia
        va._awaiting_first_gpu_frame_generation = 23
        va._on_gpu_video_frame_presented(1)

        pause = mocker.patch.object(va._player, "pause")
        set_position = mocker.patch.object(va._player, "setPosition")
        finished_spy = mocker.Mock()
        va.playbackFinished.connect(finished_spy)

        stale_position_handler(5000)
        stale_status_handler(QMediaPlayer.MediaStatus.EndOfMedia)

        pause.assert_not_called()
        set_position.assert_not_called()
        finished_spy.assert_not_called()

        va._position_changed_handler(5000)

        pause.assert_called_once_with()
        set_position.assert_called_once_with(5000 - VIDEO_COMPLETE_HOLD_BACKSTEP_MS)
        finished_spy.assert_called_once_with(
            23,
            Path("/fake/b.mov"),
            media_generation_b,
        )

    def test_current_end_is_caught_up_only_after_first_gpu_frame(
        self,
        qapp,
        mocker,
    ) -> None:
        """A legitimate early B end waits until B has presented a frame."""

        va = VideoArea()
        media_generation = va.begin_load(Path("/fake/short.mov"), 31)
        va._trim_in_ms = 0
        va._trim_out_ms = 100
        va._player._duration = 100
        va._player._position = 100
        va._player._media_status = QMediaPlayer.MediaStatus.EndOfMedia
        pause = mocker.patch.object(va._player, "pause")
        set_position = mocker.patch.object(va._player, "setPosition")
        finished_spy = mocker.Mock()
        va.playbackFinished.connect(finished_spy)

        va._position_changed_handler(100)
        va._media_status_changed_handler(QMediaPlayer.MediaStatus.EndOfMedia)

        pause.assert_not_called()
        set_position.assert_not_called()
        finished_spy.assert_not_called()

        va._awaiting_first_gpu_frame_generation = 31
        va._on_gpu_video_frame_presented(1)

        pause.assert_called_once_with()
        set_position.assert_called_once_with(100 - VIDEO_COMPLETE_HOLD_BACKSTEP_MS)
        finished_spy.assert_called_once_with(
            31,
            Path("/fake/short.mov"),
            media_generation,
        )

    def test_same_source_replay_rejects_stale_gpu_completion(
        self,
        qapp,
        mocker,
    ) -> None:
        """Replay A's queued GPU completion cannot arm replay B of the same source."""

        va = VideoArea()
        source = Path("/fake/live.mov")
        media_generation_a = va.begin_load(source, 7)
        stale_gpu_handler = va._gpu_video_frame_presented_handler

        media_generation_b = va.begin_load(source, 7)
        current_gpu_handler = va._gpu_video_frame_presented_handler
        va._awaiting_first_gpu_frame_generation = 7
        first_frame_spy = mocker.Mock()
        va.mediaFirstFrameReady.connect(first_frame_spy)

        stale_gpu_handler(media_generation_a, 1)

        assert va._awaiting_first_gpu_frame_generation == 7
        assert va._end_detection_armed_media_generation is None
        first_frame_spy.assert_not_called()

        current_gpu_handler(media_generation_b, 1)

        assert va._awaiting_first_gpu_frame_generation is None
        assert va._end_detection_armed_media_generation == media_generation_b
        first_frame_spy.assert_called_once_with(7)

    def test_surface_submission_is_emitted_for_every_current_frame(
        self,
        qapp,
        mocker,
    ) -> None:
        va = VideoArea()
        va._detail_request_generation = 41
        va._awaiting_first_gpu_frame_generation = None
        surface_spy = mocker.Mock()
        media_spy = mocker.Mock()
        va.surfaceFrameSubmitted.connect(surface_spy)
        va.mediaFirstFrameReady.connect(media_spy)

        va._on_gpu_video_frame_presented(
            3,
            media_generation=va._media_generation,
        )

        surface_spy.assert_called_once_with(41, 3)
        media_spy.assert_not_called()

    def test_adjusted_surface_submission_uses_the_same_generation_barrier(
        self,
        qapp,
        mocker,
    ) -> None:
        va = VideoArea()
        va._detail_request_generation = 42
        va.set_adjusted_preview_enabled(True)
        surface_spy = mocker.Mock()
        va.surfaceFrameSubmitted.connect(surface_spy)

        va._gpu_video_frame_presented_handler(va._media_generation, 4)

        surface_spy.assert_called_once_with(42, 4)

    def test_only_active_inner_surface_forwards_composition_submission(
        self,
        qapp,
        mocker,
    ) -> None:
        va = VideoArea()
        composed = mocker.Mock()
        va.surfaceCompositionSubmitted.connect(composed)

        va._edit_viewer.frameSubmitted.emit()
        composed.assert_not_called()

        va._renderer.frameSubmitted.emit()
        composed.assert_called_once_with()

        va.set_adjusted_preview_enabled(True)
        composed.reset_mock()
        va._renderer.frameSubmitted.emit()
        composed.assert_not_called()
        va._edit_viewer.frameSubmitted.emit()
        composed.assert_called_once_with()

    def test_hidden_surface_resource_loss_does_not_invalidate_visible_surface(
        self,
        qapp,
        mocker,
    ) -> None:
        va = VideoArea()
        invalidated = mocker.Mock()
        va.surfaceInvalidated.connect(invalidated)

        va._on_surface_resources_invalidated(va._edit_viewer)

        invalidated.assert_not_called()

    def test_surface_switch_replays_current_content_serial_before_reveal(
        self,
        qapp,
        mocker,
    ) -> None:
        va = VideoArea()
        va._detail_request_generation = 44
        va._presentation_committed = True
        va._accept_video_frames = True
        renderer_update = mocker.patch.object(va._renderer, "update_frame")
        edit_update = mocker.patch.object(va._edit_viewer, "set_video_frame")
        invalidated = mocker.Mock()
        va.surfaceInvalidated.connect(invalidated)
        frame = QVideoFrame(
            QVideoFrameFormat(
                QSize(64, 48),
                QVideoFrameFormat.PixelFormat.Format_RGBA8888,
            )
        )

        va._present_video_frame(frame)
        renderer_update.assert_called_with(
            frame,
            content_generation=va._media_generation,
            content_serial=1,
        )
        va._on_gpu_video_frame_presented(1, surface=va._renderer)

        va.set_adjusted_preview_enabled(True)

        invalidated.assert_called_with(44, 1)
        assert edit_update.call_args.kwargs["content_serial"] == 1
        va._on_gpu_video_frame_presented(1, surface=va._edit_viewer)

        va._present_video_frame(frame)
        va._on_gpu_video_frame_presented(2, surface=va._edit_viewer)
        renderer_update.reset_mock()
        invalidated.reset_mock()

        va.set_adjusted_preview_enabled(False)

        invalidated.assert_called_once_with(44, 2)
        renderer_update.assert_called_once()
        assert renderer_update.call_args.kwargs["content_serial"] == 2

    def test_rapid_surface_switch_rearms_barrier_on_already_current_target(
        self,
        qapp,
        mocker,
    ) -> None:
        """Paused raw -> edit -> raw cannot leave the edit barrier orphaned."""

        va = VideoArea()
        va._detail_request_generation = 45
        va._presentation_committed = True
        va._accept_video_frames = True
        va._retained_video_content_serial = 10
        va._surface_submitted_content_serial[va._renderer] = 10
        va._surface_submitted_content_serial[va._edit_viewer] = 9
        va._last_presented_video_frame = QVideoFrame(
            QVideoFrameFormat(
                QSize(64, 48),
                QVideoFrameFormat.PixelFormat.Format_RGBA8888,
            )
        )
        renderer_update = mocker.patch.object(va._renderer, "update_frame")
        edit_update = mocker.patch.object(va._edit_viewer, "set_video_frame")
        invalidated = mocker.Mock()
        submitted = mocker.Mock()
        va.surfaceInvalidated.connect(invalidated)
        va.surfaceFrameSubmitted.connect(submitted)
        edit_handler = va._gpu_video_frame_presented_handlers[va._edit_viewer]
        raw_handler = va._gpu_video_frame_presented_handlers[va._renderer]

        va.set_adjusted_preview_enabled(True)
        va.set_adjusted_preview_enabled(False)

        assert invalidated.call_args_list == [call(45, 10), call(45, 10)]
        assert edit_update.call_args.kwargs["content_serial"] == 10
        renderer_update.assert_called_once()
        assert renderer_update.call_args.kwargs["content_serial"] == 10

        edit_handler(va._media_generation, 10)
        submitted.assert_not_called()

        raw_handler(va._media_generation, 10)
        submitted.assert_called_once_with(45, 10)

    def test_resource_loss_replay_cannot_orphan_barrier_after_surface_switch(
        self,
        qapp,
        mocker,
    ) -> None:
        """A deferred edit replay is replaced by a fresh raw submission."""

        va = VideoArea()
        va._detail_request_generation = 46
        va._presentation_committed = True
        va._accept_video_frames = True
        va._retained_video_content_serial = 10
        va._surface_submitted_content_serial[va._renderer] = 10
        va._surface_stack.setCurrentWidget(va._edit_viewer)
        va._adjusted_preview_enabled = True
        va._last_presented_video_frame = QVideoFrame(
            QVideoFrameFormat(
                QSize(64, 48),
                QVideoFrameFormat.PixelFormat.Format_RGBA8888,
            )
        )
        submit = mocker.patch.object(va, "_submit_video_frame_to_surface")
        invalidated = mocker.Mock()
        va.surfaceInvalidated.connect(invalidated)

        va._on_surface_resources_invalidated(va._edit_viewer)
        va.set_adjusted_preview_enabled(False)
        qapp.processEvents()

        assert invalidated.call_args_list == [call(46, 10), call(46, 10)]
        submit.assert_called_once()
        assert submit.call_args.args[1] is va._renderer
        assert submit.call_args.kwargs["content_serial"] == 10

    def test_resource_loss_requeues_retained_paused_frame(
        self,
        qapp,
        mocker,
    ) -> None:
        va = VideoArea()
        fmt = QVideoFrameFormat(
            QSize(64, 48),
            QVideoFrameFormat.PixelFormat.Format_RGBA8888,
        )
        va._last_presented_video_frame = QVideoFrame(fmt)
        va._retained_video_content_serial = 5
        va._presentation_committed = True
        va._accept_video_frames = True
        va._detail_request_generation = 43
        submit = mocker.patch.object(va, "_submit_video_frame_to_surface")
        invalidated = mocker.Mock()
        va.surfaceInvalidated.connect(invalidated)

        va._on_surface_resources_invalidated(va._renderer)
        qapp.processEvents()

        invalidated.assert_called_once_with(43, 5)
        submit.assert_called_once()

    def test_resource_loss_replay_is_rejected_after_generation_changes(
        self,
        qapp,
        mocker,
    ) -> None:
        va = VideoArea()
        fmt = QVideoFrameFormat(
            QSize(64, 48),
            QVideoFrameFormat.PixelFormat.Format_RGBA8888,
        )
        va._last_presented_video_frame = QVideoFrame(fmt)
        va._retained_video_content_serial = 6
        va._presentation_committed = True
        va._accept_video_frames = True
        submit = mocker.patch.object(va, "_submit_video_frame_to_surface")

        va._on_surface_resources_invalidated(va._renderer)
        va._media_generation += 1
        qapp.processEvents()

        submit.assert_not_called()

    def test_load_video_clears_frame(self, qapp, mocker):
        """load_video should clear the renderer frame."""
        va = VideoArea()
        mocker.patch.object(va._player, "setSource")
        mocker.patch.object(va._player, "setPosition")
        mock_clear = mocker.patch.object(va._renderer, "clear_frame")
        mocker.patch(
            "iPhoto.gui.ui.widgets.video_area.probe_video_rotation",
            return_value=(0, 0, 0),
        )

        va.present_video(Path("/fake/video.mp4"))

        mock_clear.assert_called_once()

    def test_begin_load_never_probes_on_gui_thread(self, qapp, mocker):
        """begin_load sets source while rotation arrives through commit."""
        va = VideoArea()
        mocker.patch.object(va._player, "setSource")
        mocker.patch.object(va._player, "setPosition")
        mocker.patch.object(va._renderer, "clear_frame")
        mock_set_rot = mocker.patch.object(va._renderer, "set_container_rotation")
        probe = mocker.patch(
            "iPhoto.gui.ui.widgets.video_area.probe_video_rotation",
            return_value=(90, 1920, 1440),
        )

        va._end_detection_armed_media_generation = va._media_generation
        media_generation = va.begin_load(Path("/fake/portrait.mov"), 7)
        va.commit_presentation(
            VideoPresentationState(7, {}, None, False, 90, 1920, 1440, False)
        )

        probe.assert_not_called()
        assert media_generation == va._media_generation
        assert va._end_detection_armed_media_generation is None
        assert mock_set_rot.call_args_list[-1] == call(90, 1920, 1440)

    @pytest.mark.parametrize("surface_kind", ("native", "adjusted"))
    def test_video_area_stages_frame_without_completing_suppression(
        self,
        qapp,
        mocker,
        surface_kind,
    ):
        va = VideoArea()
        va._media_generation = 9
        image = QImage(64, 48, QImage.Format.Format_RGBA8888)
        image.fill(0xFF123456)
        frame = QVideoFrame(image)
        surface = va._renderer if surface_kind == "native" else va._edit_viewer
        complete = mocker.patch.object(surface, "complete_presentation_transition")

        if surface_kind == "native":
            install = mocker.patch.object(surface, "update_frame")
        else:
            mocker.patch(
                "iPhoto.gui.ui.widgets.video_area._resolve_frame_rotation_cw",
                return_value=0,
            )
            mocker.patch.object(surface, "set_pending_video_source_rotation")
            install = mocker.patch.object(surface, "set_video_frame")

        va._submit_video_frame_to_surface(frame, surface, content_serial=3)

        install.assert_called_once()
        complete.assert_not_called()

    def test_native_frame_install_failure_keeps_suppression(self, qapp, mocker):
        va = VideoArea()
        va._media_generation = 10
        surface = va._renderer
        surface.begin_presentation_transition(10)
        complete = mocker.patch.object(
            surface,
            "complete_presentation_transition",
            wraps=surface.complete_presentation_transition,
        )
        mocker.patch.object(
            surface,
            "update_frame",
            side_effect=RuntimeError("native install failed"),
        )
        frame = QVideoFrame(QImage(64, 48, QImage.Format.Format_RGBA8888))

        with pytest.raises(RuntimeError, match="native install failed"):
            va._submit_video_frame_to_surface(frame, surface, content_serial=4)

        complete.assert_not_called()
        assert surface._presentation_suppressed_generation == 10
        assert surface._rendered_content_identity is None

    @pytest.mark.parametrize("failure_stage", ("rotation", "install"))
    def test_adjusted_frame_failure_keeps_suppression(
        self,
        qapp,
        mocker,
        failure_stage,
    ):
        va = VideoArea()
        va._media_generation = 11
        va._adjusted_first_frame_pending = True
        surface = va._edit_viewer
        surface.begin_presentation_transition(11)
        complete = mocker.patch.object(
            surface,
            "complete_presentation_transition",
            wraps=surface.complete_presentation_transition,
        )
        if failure_stage == "rotation":
            mocker.patch(
                "iPhoto.gui.ui.widgets.video_area._resolve_frame_rotation_cw",
                side_effect=RuntimeError("rotation failed"),
            )
        else:
            mocker.patch(
                "iPhoto.gui.ui.widgets.video_area._resolve_frame_rotation_cw",
                return_value=0,
            )
            mocker.patch.object(surface, "set_pending_video_source_rotation")
            mocker.patch.object(
                surface,
                "set_video_frame",
                side_effect=RuntimeError("install failed"),
            )
        image = QImage(64, 48, QImage.Format.Format_RGBA8888)
        image.fill(0xFF654321)
        frame = QVideoFrame(image)

        with pytest.raises(RuntimeError):
            va._submit_video_frame_to_surface(frame, surface, content_serial=5)

        complete.assert_not_called()
        assert surface._presentation_suppressed_generation == 11
        assert surface._rendered_content_identity is None
        assert va._adjusted_first_frame_pending is True

    def test_load_video_handles_probe_failure(self, qapp, mocker):
        """load_video should still work when ffprobe returns no rotation."""
        va = VideoArea()
        mocker.patch.object(va._player, "setSource")
        mocker.patch.object(va._player, "setPosition")
        mocker.patch.object(va._renderer, "clear_frame")
        mock_set_rot = mocker.patch.object(va._renderer, "set_container_rotation")
        mocker.patch(
            "iPhoto.gui.ui.widgets.video_area.probe_video_rotation",
            return_value=(0, 0, 0),
        )

        va.present_video(Path("/fake/video.mp4"))

        assert mock_set_rot.call_args_list[-1] == call(0, 0, 0)

    def _setup_load_video_mocks(self, va, mocker, player_duration: int = 0):
        """Helper: patch common load_video dependencies."""
        mock_set_source = mocker.patch.object(va._player, "setSource")
        mocker.patch.object(va._player, "setPosition")
        mocker.patch.object(va._renderer, "clear_frame")
        mocker.patch.object(va._renderer, "set_container_rotation")
        mocker.patch(
            "iPhoto.gui.ui.widgets.video_area.probe_video_rotation",
            return_value=(0, 0, 0),
        )
        mocker.patch(
            "iPhoto.gui.ui.widgets.video_area.get_linux_180_prerotate_hint",
            return_value=False,
        )
        mocker.patch.object(va._player, "duration", return_value=player_duration)
        return mock_set_source

    def test_load_video_same_source_reload_uses_prev_duration_when_player_reports_zero(
        self, qapp, mocker
    ):
        """Same-source reload: when player.duration() returns 0 _on_duration_changed
        must be called with the previously known duration so trim stays valid."""
        va = VideoArea()
        path = Path("/fake/video.mp4")
        # Simulate the clip was previously loaded and its duration is known.
        va._current_source = path
        va._current_duration_ms = 5000
        self._setup_load_video_mocks(va, mocker, player_duration=0)
        mock_on_dur = mocker.patch.object(va, "_on_duration_changed")

        va.present_video(path)

        # The fallback to the previous duration must fire.
        mock_on_dur.assert_called_once_with(5000)

    def test_load_video_same_source_reload_prefers_prev_duration_over_stale_nonzero_value(
        self, qapp, mocker
    ):
        """Same-source reload should reuse the known duration even when Qt
        immediately reports a stale non-zero duration."""
        va = VideoArea()
        path = Path("/fake/video.mp4")
        va._current_source = path
        va._current_duration_ms = 5000
        self._setup_load_video_mocks(va, mocker, player_duration=5234)
        mock_on_dur = mocker.patch.object(va, "_on_duration_changed")

        va.present_video(path)

        mock_on_dur.assert_called_once_with(5000)

    def test_load_video_different_source_does_not_use_prev_duration_fallback(
        self, qapp, mocker
    ):
        """Different source: when player.duration() returns 0 do NOT fall back to
        the previous clip's duration — that would corrupt the new clip's trim range."""
        va = VideoArea()
        va._current_source = Path("/fake/old.mp4")
        va._current_duration_ms = 5000
        self._setup_load_video_mocks(va, mocker, player_duration=0)
        mock_on_dur = mocker.patch.object(va, "_on_duration_changed")

        va.present_video(Path("/fake/new.mp4"))

        # No fallback for a different source.
        mock_on_dur.assert_not_called()

    def test_load_video_on_macos_clears_previous_source_before_loading_next(
        self, qapp, mocker
    ):
        """macOS AVFoundation should release the old source before a new one loads."""
        va = VideoArea()
        va._current_source = Path("/fake/old.mov")
        mock_set_source = self._setup_load_video_mocks(va, mocker, player_duration=0)
        mock_stop = mocker.patch.object(va._player, "stop")
        mocker.patch("iPhoto.gui.ui.widgets.video_area.sys.platform", "darwin")

        va.present_video(Path("/fake/new.mov"))

        mock_stop.assert_not_called()
        assert mock_set_source.call_count == 2
        assert mock_set_source.call_args_list[0].args[0].isEmpty()
        assert mock_set_source.call_args_list[1].args[0].toLocalFile() == "/fake/new.mov"

    def test_load_video_off_macos_does_not_clear_previous_source_first(
        self, qapp, mocker
    ):
        """Other platforms keep the existing load path unchanged."""
        va = VideoArea()
        va._current_source = Path("/fake/old.mp4")
        mock_set_source = self._setup_load_video_mocks(va, mocker, player_duration=0)
        mock_stop = mocker.patch.object(va._player, "stop")
        mocker.patch("iPhoto.gui.ui.widgets.video_area.sys.platform", "linux")

        va.present_video(Path("/fake/new.mp4"))

        mock_stop.assert_not_called()
        mock_set_source.assert_called_once()
        assert mock_set_source.call_args.args[0].toLocalFile() == "/fake/new.mp4"

    def test_stop_clears_frame_and_source(self, qapp, mocker):
        """stop() should clear the renderer frame and release the media source."""
        va = VideoArea()
        mock_stop = mocker.patch.object(va._player, "stop")
        mock_set_source = mocker.patch.object(va._player, "setSource")
        mock_set_output = mocker.patch.object(va._player, "setVideoOutput")
        mock_clear = mocker.patch.object(va._renderer, "clear_frame")
        va._end_detection_armed_media_generation = va._media_generation

        va.stop()

        mock_stop.assert_not_called()
        # Source should be cleared (empty QUrl)
        mock_set_source.assert_called_once()
        called_url = mock_set_source.call_args[0][0]
        assert called_url.isEmpty()
        mock_set_output.assert_called_once_with(None)
        # Renderer frame should be cleared
        mock_clear.assert_called_once()
        assert va._end_detection_armed_media_generation is None

    def test_stop_releases_frames_and_detaches_sink_before_source_clear(self, qapp, mocker):
        """No backend teardown API may run while downstream frames are retained."""
        va = VideoArea()
        va._pending_video_frame = mocker.Mock()
        va._last_presented_video_frame = mocker.Mock()
        events: list[str] = []

        mocker.patch.object(
            va._renderer,
            "clear_frame",
            side_effect=lambda: events.append("renderer"),
        )
        mocker.patch.object(va._edit_viewer, "clear", side_effect=lambda: events.append("edit"))

        def detach_output(output):
            assert output is None
            assert va._accept_video_frames is False
            assert va._pending_video_frame is None
            assert va._last_presented_video_frame is None
            events.append("detach")

        def clear_source(url):
            assert url.isEmpty()
            assert va._video_output_attached is False
            events.append("source")

        mocker.patch.object(va._player, "setVideoOutput", side_effect=detach_output)
        mocker.patch.object(va._player, "setSource", side_effect=clear_source)
        mock_stop = mocker.patch.object(va._player, "stop")

        va.stop()

        assert events[:4] == ["renderer", "edit", "detach", "source"]
        mock_stop.assert_not_called()

    def test_load_video_rebinds_sink_after_stop(self, qapp, mocker):
        """A video loaded after a full unload should receive frames again."""
        va = VideoArea()
        mock_set_output = mocker.patch.object(va._player, "setVideoOutput")
        mock_set_source = mocker.patch.object(va._player, "setSource")
        mocker.patch.object(va._player, "setPosition")
        mocker.patch.object(va._renderer, "set_container_rotation")
        mocker.patch(
            "iPhoto.gui.ui.widgets.video_area.probe_video_rotation",
            return_value=(0, 0, 0),
        )
        mocker.patch(
            "iPhoto.gui.ui.widgets.video_area.get_linux_180_prerotate_hint",
            return_value=False,
        )

        va.stop()
        stopped_generation = va._media_generation
        va.present_video(Path("/fake/new.mp4"))

        assert mock_set_output.call_args_list == [call(None), call(va._video_sink)]
        assert mock_set_source.call_count == 2
        assert mock_set_source.call_args_list[0].args[0].isEmpty()
        assert (
            mock_set_source.call_args_list[1].args[0].toLocalFile()
            == "/fake/new.mp4"
        )
        assert va._media_generation == stopped_generation + 1
        assert va._video_output_attached is True
        assert va._accept_video_frames is True

    def test_adjusted_preview_uses_direct_video_frame_path(self, qapp, mocker):
        """Adjusted video preview should bypass QImage conversion."""
        va = VideoArea()
        va.set_adjusted_preview_enabled(True)

        frame = mocker.Mock()
        frame.isValid.return_value = True
        mock_set_video_frame = mocker.patch.object(va._edit_viewer, "set_video_frame")
        mock_to_image = mocker.patch.object(frame, "toImage")

        va._on_video_frame(frame)

        mock_set_video_frame.assert_called_once()
        mock_to_image.assert_not_called()

    def test_adjusted_preview_forwards_resolved_container_rotation(self, qapp, mocker):
        """Adjusted preview should keep portrait container rotation on the GL path."""

        va = VideoArea()
        va.set_adjusted_preview_enabled(True)
        mocker.patch.object(va._player, "setSource")
        mocker.patch.object(va._player, "setPosition")
        mocker.patch.object(va._renderer, "clear_frame")
        mocker.patch.object(va._renderer, "set_container_rotation")
        mocker.patch.object(va._renderer, "set_linux_180_hint")
        mocker.patch.object(va._edit_viewer, "set_adjustments")
        mocker.patch.object(va._edit_viewer, "clear")
        mock_set_pending_source_rotation = mocker.patch.object(
            va._edit_viewer,
            "set_pending_video_source_rotation",
        )
        mock_set_video_frame = mocker.patch.object(va._edit_viewer, "set_video_frame")
        mocker.patch(
            "iPhoto.gui.ui.widgets.video_area.probe_video_rotation",
            return_value=(90, 1920, 1440),
        )
        mocker.patch(
            "iPhoto.gui.ui.widgets.video_area.get_linux_180_prerotate_hint",
            return_value=False,
        )

        va.begin_load(Path("/fake/IMG_3160.MOV"), 8)
        va.commit_presentation(
            VideoPresentationState(8, {}, None, True, 90, 1920, 1440, False)
        )

        frame = QVideoFrame(
            QVideoFrameFormat(
                QSize(1920, 1440),
                QVideoFrameFormat.PixelFormat.Format_RGBA8888,
            )
        )
        va._on_video_frame(frame)

        assert mock_set_pending_source_rotation.call_args_list[-1] == call(90)
        mock_set_video_frame.assert_called_once()

    def test_adjusted_preview_requests_stack_redraw_when_frame_arrives(self, qapp, mocker):
        """Edit preview frames should also invalidate the parent stack on Linux."""

        va = VideoArea()
        va.set_adjusted_preview_enabled(True)
        mock_set_video_frame = mocker.patch.object(va._edit_viewer, "set_video_frame")
        mock_stack_update = mocker.patch.object(va._surface_stack, "update")
        mock_area_update = mocker.patch.object(va, "update")
        mocker.patch.object(va._edit_viewer, "set_pending_video_source_rotation")

        frame = mocker.Mock()
        frame.surfaceFormat.return_value = mocker.Mock()

        mocker.patch(
            "iPhoto.gui.ui.widgets.video_area._resolve_frame_rotation_cw",
            return_value=0,
        )

        va._on_video_frame(frame)

        mock_set_video_frame.assert_called_once()
        mock_stack_update.assert_called_once()
        mock_area_update.assert_called_once()

    def test_on_duration_changed_initialises_trim_when_unset(self, qapp, mocker):
        """When no trim range is set, duration change should initialise trim to full range."""
        va = VideoArea()
        mocker.patch.object(va._player_bar, "set_duration")

        va._on_duration_changed(5000)

        assert va._trim_in_ms == 0
        assert va._trim_out_ms == 5000

    def test_on_duration_changed_clamps_trim_out_to_duration(self, qapp, mocker):
        """Trim out beyond the actual duration should be clamped."""
        va = VideoArea()
        va._trim_in_ms = 1000
        va._trim_out_ms = 9000  # stale value beyond real duration
        mocker.patch.object(va._player_bar, "set_duration")
        mocker.patch.object(va._player, "position", return_value=2000)
        mock_set_pos = mocker.patch.object(va._player, "setPosition")

        va._on_duration_changed(5000)

        assert va._trim_in_ms == 1000
        assert va._trim_out_ms == 5000
        mock_set_pos.assert_not_called()  # position (2000) is within clamped range

    def test_on_duration_changed_seeks_back_when_position_beyond_trim_out(self, qapp, mocker):
        """Player position beyond the clamped trim_out should trigger a seek."""
        va = VideoArea()
        va._trim_in_ms = 1000
        va._trim_out_ms = 9000
        mocker.patch.object(va._player_bar, "set_duration")
        mocker.patch.object(va._player, "position", return_value=8000)
        mock_set_pos = mocker.patch.object(va._player, "setPosition")

        va._on_duration_changed(5000)

        assert va._trim_out_ms == 5000
        mock_set_pos.assert_called_once_with(5000)

    def test_on_duration_changed_resets_to_full_when_trim_collapses(self, qapp, mocker):
        """When clamping causes trim_in >= trim_out, reset to full range."""
        va = VideoArea()
        # Both trim values exceed the real duration (4000 ms), so after clamping
        # both become 4000 and the range is invalid (trim_in == trim_out).
        va._trim_in_ms = 6000
        va._trim_out_ms = 9000
        mocker.patch.object(va._player_bar, "set_duration")
        mocker.patch.object(va._player, "position", return_value=0)
        mocker.patch.object(va._player, "setPosition")

        va._on_duration_changed(4000)

        assert va._trim_in_ms == 0
        assert va._trim_out_ms == 4000

    def test_space_key_does_not_trigger_playback_in_widget(self, qapp, mocker):
        """Space key in VideoArea.keyPressEvent is now a no-op; play/pause is
        handled globally by AppShortcutManager, not the widget's keyPressEvent."""
        va = VideoArea()
        mock_play = mocker.patch.object(va, "play")
        mock_pause = mocker.patch.object(va, "pause")

        # Space delivered directly to keyPressEvent should NOT trigger playback
        # (the window shortcut in AppShortcutManager intercepts it first).
        va.keyPressEvent(
            QKeyEvent(QKeyEvent.Type.KeyPress, Qt.Key.Key_Space, Qt.KeyboardModifier.NoModifier)
        )
        mock_play.assert_not_called()
        mock_pause.assert_not_called()

    def test_up_down_shortcuts_adjust_volume_in_playback(self, qapp, mocker):
        """Up/Down should raise/lower volume in 5-step increments."""
        va = VideoArea()
        mock_volume = mocker.patch.object(va._audio_output, "volume", side_effect=[0.4, 0.45])
        mock_set_volume = mocker.patch.object(va, "set_volume")
        mock_activity = mocker.patch.object(va, "_on_mouse_activity")

        va.keyPressEvent(
            QKeyEvent(QKeyEvent.Type.KeyPress, Qt.Key.Key_Up, Qt.KeyboardModifier.NoModifier)
        )
        va.keyPressEvent(
            QKeyEvent(QKeyEvent.Type.KeyPress, Qt.Key.Key_Down, Qt.KeyboardModifier.NoModifier)
        )

        assert mock_volume.call_count == 2
        assert mock_set_volume.call_args_list == [call(45), call(40)]
        assert mock_activity.call_count == 2

    def test_playback_shortcuts_are_ignored_in_edit_mode(self, qapp, mocker):
        """Up/Down volume shortcuts should not trigger video controls during edit mode."""
        va = VideoArea()
        va.set_edit_mode_active(True)
        mock_set_volume = mocker.patch.object(va, "set_volume")

        va.keyPressEvent(
            QKeyEvent(QKeyEvent.Type.KeyPress, Qt.Key.Key_Up, Qt.KeyboardModifier.NoModifier)
        )

        mock_set_volume.assert_not_called()



def test_gl_image_viewer_reuses_adjustments_for_successive_video_frames(qapp, mocker):
    """Streaming frames with unchanged adjustments should not rebuild LUT state."""

    viewer = GLImageViewer()
    fmt = QVideoFrameFormat(QSize(320, 240), QVideoFrameFormat.PixelFormat.Format_RGBA8888)
    frame = QVideoFrame(fmt)
    viewer._adjustments = {"Exposure": 0.25}

    mock_set_adjustments = mocker.patch.object(viewer, "set_adjustments")

    viewer.set_video_frame(frame, {"Exposure": 0.25}, reset_view=False)

    mock_set_adjustments.assert_not_called()
    assert viewer._video_frame is frame
    assert viewer._video_frame_dirty is True


def test_gl_image_viewer_defers_video_reset_until_texture_upload(qapp, mocker):
    """Video crop framing should wait until the first frame texture exists."""

    viewer = GLImageViewer()
    fmt = QVideoFrameFormat(QSize(320, 240), QVideoFrameFormat.PixelFormat.Format_RGBA8888)
    frame = QVideoFrame(fmt)
    viewer._adjustments = {"Crop_CX": 0.5, "Crop_CY": 0.5, "Crop_W": 0.6, "Crop_H": 0.6}

    mock_reset_zoom = mocker.patch.object(viewer, "reset_zoom")

    viewer.set_video_frame(frame, viewer._adjustments, reset_view=True)

    mock_reset_zoom.assert_not_called()
    assert viewer._pending_video_reset_view is True


def test_gl_image_viewer_resets_after_first_video_upload(qapp, mocker):
    """Deferred video framing should run once the frame texture has been uploaded."""

    viewer = GLImageViewer()
    viewer._gl_initialized = True
    viewer._using_video_frame_source = True
    viewer._video_frame_dirty = True
    frame = mocker.Mock()
    viewer._video_frame = frame
    viewer._pending_video_reset_view = True

    gl_funcs = mocker.Mock()
    viewer._gl_funcs = gl_funcs

    renderer = mocker.Mock()
    renderer.has_texture.return_value = True
    renderer.texture_size.return_value = (320, 240)
    viewer._renderer = renderer

    mocker.patch.object(viewer, "_update_cover_scale")
    mock_reset_zoom = mocker.patch.object(viewer, "reset_zoom")
    target = mocker.Mock()
    target.pixelSize.return_value = QSize(320, 240)
    mocker.patch.object(viewer, "renderTarget", return_value=target)

    cb = mocker.Mock()

    viewer.render(cb)

    renderer.upload_video_frame.assert_called_once_with(frame)
    mock_reset_zoom.assert_called_once()
    assert viewer._pending_video_reset_view is False


def test_gl_image_viewer_initialize_uses_context_extra_functions(qapp, mocker):
    """QRhi-backed viewer init should resolve GL calls from the current context."""

    mocker.patch.dict("os.environ", {"IPHOTO_RHI_BACKEND": "opengl"})
    viewer = GLImageViewer()
    rhi = mocker.Mock()
    gl_funcs = mocker.Mock()
    context = mocker.Mock()
    context.extraFunctions.return_value = gl_funcs

    mocker.patch.object(viewer, "rhi", return_value=rhi)
    mocker.patch(
        "iPhoto.gui.ui.widgets.gl_image_viewer.widget.QOpenGLContext.currentContext",
        return_value=context,
    )
    mock_renderer_cls = mocker.patch(
        "iPhoto.gui.ui.widgets.gl_image_viewer.widget.GLRenderer",
    )
    mocker.patch.object(viewer._adjustment_applicator, "invalidate_cache")
    mocker.patch.object(viewer._adjustment_applicator, "update_curve_lut_if_needed")
    mocker.patch.object(viewer._adjustment_applicator, "update_levels_lut_if_needed")

    viewer.initialize(mocker.Mock())

    rhi.makeThreadLocalNativeContextCurrent.assert_called_once()
    context.extraFunctions.assert_called_once_with()
    mock_renderer_cls.assert_called_once_with(gl_funcs, parent=viewer)
    assert viewer._gl_funcs is gl_funcs


def test_gl_image_viewer_render_declares_external_content_pass(qapp, mocker):
    """Raw GL rendering must declare ExternalContent before beginExternal()."""

    viewer = GLImageViewer()
    viewer._uses_raw_gl = True
    viewer._gl_initialized = True
    viewer._gl_funcs = mocker.Mock()
    viewer._renderer = mocker.Mock()
    viewer._renderer.has_texture.return_value = False

    target = mocker.Mock()
    target.pixelSize.return_value = QSize(320, 240)
    mocker.patch.object(viewer, "renderTarget", return_value=target)

    cb = mocker.Mock()

    viewer.render(cb)

    assert cb.beginPass.call_args.kwargs["flags"] == QRhiCommandBuffer.BeginPassFlag.ExternalContent


@pytest.mark.parametrize("rotation", [90, 180, 270])
@pytest.mark.parametrize("user_steps", [0, 1])
def test_rgba_conversion_applies_source_rotation_once_and_keeps_user_rotation(qapp, rotation, user_steps):
    fmt = QVideoFrameFormat(QSize(4, 2), QVideoFrameFormat.PixelFormat.Format_RGBA8888)
    fmt.setRotation(QtVideo.Rotation(rotation))
    frame = QVideoFrame(fmt)
    assert frame.map(QVideoFrame.MapMode.WriteOnly)
    try:
        for y in range(2):
            for x in range(4):
                offset = y * frame.bytesPerLine(0) + x * 4
                frame.bits(0)[offset:offset + 4] = bytes((y * 4 + x, 0, 0, 255))
    finally:
        frame.unmap()
    image = frame.toImage()
    assert image.pixelColor(0, 0).red() == {90: 4, 180: 7, 270: 3}[rotation]
    renderer = VideoRendererWidget()
    renderer.set_container_rotation(rotation, 4, 2)
    renderer.set_user_rotate90_steps(user_steps)
    renderer.update_frame(frame)
    renderer._tex_rgba = Mock()
    renderer._tex_rgba.pixelSize.return_value = image.size()
    assert renderer._upload_frame(Mock(), Mock())
    assert renderer._rotate90_steps == user_steps
    expected = QSizeF(image.size())
    assert renderer.native_size() == (expected.transposed() if user_steps else expected)
    renderer._current_frame = None  # The renderer releases the frame after upload.
    renderer.set_user_rotate90_steps(3)
    assert renderer._rotate90_steps == 3 and renderer.native_size() == expected.transposed()
    renderer.close()


@pytest.mark.parametrize(
    ("frame_size", "image_size", "qt_rotation", "is_rotated"),
    [
        ((192, 144), (144, 192), 0, True),
        ((192, 144), (192, 144), 180, True),
        ((192, 144), (192, 144), 0, False),
        ((96, 96), (96, 96), 0, False),
        ((96, 96), (96, 96), 270, True),
    ],
)
def test_texture_manager_detects_rotation_in_toimage_fallback(
    qapp, mocker, frame_size, image_size, qt_rotation, is_rotated,
):
    """Fallback ``toImage()`` uploads should flag Qt-applied frame rotation."""

    manager = TextureManager()
    mocker.patch.object(manager, "upload_texture")

    fmt = Mock()
    fmt.frameWidth.return_value, fmt.frameHeight.return_value = frame_size
    fmt.rotation.return_value = qt_rotation
    fmt.pixelFormat.return_value = object()
    fmt.colorSpace.return_value = Mock()
    fmt.colorTransfer.return_value = Mock()
    fmt.colorRange.return_value = Mock()

    frame = Mock()
    frame.isValid.return_value = True
    frame.surfaceFormat.return_value = fmt
    frame.toImage.return_value = QImage(*image_size, QImage.Format.Format_RGBA8888)

    manager.upload_video_frame(frame)

    assert manager.last_video_upload_pre_rotated() is is_rotated


def test_video_area_coalesces_queued_frames_onto_gui_loop(qapp, mocker):
    """Queued video-sink frames should present only the latest frame once."""

    va = VideoArea()
    va._accept_video_frames = True
    first = mocker.Mock()
    first.isValid.return_value = True
    second = mocker.Mock()
    second.isValid.return_value = True

    scheduled: list[object] = []
    mocker.patch(
        "iPhoto.gui.ui.widgets.video_area.QTimer.singleShot",
        side_effect=lambda _ms, callback: scheduled.append(callback),
    )
    mock_present = mocker.patch.object(va, "_present_video_frame")

    va._queue_video_frame(first)
    va._queue_video_frame(second)

    assert len(scheduled) == 1
    assert va._video_frame_dispatch_pending is True

    scheduled[0]()

    mock_present.assert_called_once()
    assert mock_present.call_args[0][0] is second
    assert va._video_frame_dispatch_pending is False


def test_video_area_drops_frames_from_an_old_generation(qapp, mocker):
    """A queued sink delivery from an unloaded source must not enter pending state."""

    va = VideoArea()
    va._media_generation = 4
    va._accept_video_frames = True
    frame = mocker.Mock()
    frame.isValid.return_value = True
    mock_schedule = mocker.patch("iPhoto.gui.ui.widgets.video_area.QTimer.singleShot")

    va._queue_video_frame(frame, generation=3)

    assert va._pending_video_frame is None
    assert va._video_frame_dispatch_pending is False
    mock_schedule.assert_not_called()


def test_old_flush_cannot_clear_new_generation_pending_frame(qapp, mocker):
    """A delayed old callback must leave the new source's coalesced frame intact."""

    va = VideoArea()
    va._media_generation = 8
    va._accept_video_frames = True
    new_frame = mocker.Mock()
    new_frame.isValid.return_value = True
    va._pending_video_frame = new_frame
    va._pending_video_frame_generation = 8
    va._video_frame_dispatch_pending = True
    va._video_frame_dispatch_generation = 8
    mock_present = mocker.patch.object(va, "_present_video_frame")

    va._flush_pending_video_frame(7)

    assert va._pending_video_frame is new_frame
    assert va._pending_video_frame_generation == 8
    assert va._video_frame_dispatch_pending is True
    assert va._video_frame_dispatch_generation == 8
    mock_present.assert_not_called()


def test_texture_manager_uses_qimage_fallback_for_linux_nv12_frames(qapp, mocker, monkeypatch):
    """Linux preview should route NV12 frames through ``toImage()`` for stability."""

    manager = TextureManager()
    mock_upload_texture = mocker.patch.object(manager, "upload_texture")

    fmt = Mock()
    fmt.frameWidth.return_value = 1920
    fmt.frameHeight.return_value = 1080
    fmt.pixelFormat.return_value = QVideoFrameFormat.PixelFormat.Format_NV12
    fmt.colorSpace.return_value = Mock()
    fmt.colorTransfer.return_value = Mock()
    fmt.colorRange.return_value = Mock()

    frame = Mock()
    frame.isValid.return_value = True
    frame.surfaceFormat.return_value = fmt
    frame.toImage.return_value = QImage(1920, 1080, QImage.Format.Format_RGBA8888)
    frame.map.side_effect = AssertionError("Linux NV12 fallback should not map plane data")

    monkeypatch.setattr(gl_texture_manager_module.sys, "platform", "linux")

    manager.upload_video_frame(frame)

    mock_upload_texture.assert_called_once()
    assert manager.last_video_upload_pre_rotated() is False


def test_gl_image_viewer_clears_source_rotation_when_qt_fallback_is_prerotated(qapp, mocker):
    """Qt-applied rotation in fallback uploads should not be rotated again by GL."""

    viewer = GLImageViewer()
    viewer._gl_initialized = True
    viewer._using_video_frame_source = True
    viewer._video_frame_dirty = True
    viewer._pending_source_rotate90_steps = 1
    frame = mocker.Mock()
    viewer._video_frame = frame

    gl_funcs = mocker.Mock()
    viewer._gl_funcs = gl_funcs

    renderer = mocker.Mock()
    renderer.has_texture.return_value = True
    renderer.last_video_upload_pre_rotated.return_value = True
    renderer.texture_size.return_value = (1440, 1920)
    viewer._renderer = renderer

    mocker.patch.object(viewer, "_update_cover_scale")
    mocker.patch.object(viewer, "reset_zoom")
    target = mocker.Mock()
    target.pixelSize.return_value = QSize(320, 240)
    mocker.patch.object(viewer, "renderTarget", return_value=target)

    cb = mocker.Mock()

    viewer.render(cb)

    assert viewer._source_rotate90_steps == 0


def test_gl_image_viewer_defers_rotation_until_new_video_frame_upload(qapp, mocker):
    """Queued frame rotation should not mutate the currently displayed texture."""

    viewer = GLImageViewer()
    viewer._using_video_frame_source = True
    viewer._source_rotate90_steps = 0

    mock_update_crop = mocker.patch.object(viewer, "_update_crop_perspective_state")
    mock_reapply_view = mocker.patch.object(viewer, "_reapply_locked_crop_view")
    mock_reapply_center = mocker.patch.object(viewer, "_reapply_locked_crop_center")
    mock_update = mocker.patch.object(viewer, "update")

    viewer.set_pending_video_source_rotation(90)

    assert viewer._source_rotate90_steps == 0
    assert viewer._pending_source_rotate90_steps == 1
    mock_update_crop.assert_not_called()
    mock_reapply_view.assert_not_called()
    mock_reapply_center.assert_not_called()
    mock_update.assert_not_called()


def test_gl_image_viewer_applies_pending_rotation_after_video_frame_upload(qapp, mocker):
    """Non-prerotated uploads should adopt the queued frame rotation once uploaded."""

    viewer = GLImageViewer()
    viewer._gl_initialized = True
    viewer._using_video_frame_source = True
    viewer._video_frame_dirty = True
    viewer._pending_source_rotate90_steps = 1
    frame = mocker.Mock()
    viewer._video_frame = frame

    gl_funcs = mocker.Mock()
    viewer._gl_funcs = gl_funcs

    renderer = mocker.Mock()
    renderer.has_texture.return_value = True
    renderer.last_video_upload_pre_rotated.return_value = False
    renderer.texture_size.return_value = (1920, 1440)
    viewer._renderer = renderer

    mock_update_cover_scale = mocker.patch.object(viewer, "_update_cover_scale")
    mocker.patch.object(viewer, "reset_zoom")
    target = mocker.Mock()
    target.pixelSize.return_value = QSize(320, 240)
    mocker.patch.object(viewer, "renderTarget", return_value=target)

    cb = mocker.Mock()

    viewer.render(cb)

    assert viewer._source_rotate90_steps == 1
    assert viewer._pending_source_rotate90_steps is None
    mock_update_cover_scale.assert_called()


def test_gl_image_viewer_immediate_linux_upload_consumes_pending_frame(qapp, mocker):
    """Linux immediate-upload path should consume pending frame before render."""

    viewer = GLImageViewer()
    viewer._gl_initialized = True
    viewer._using_video_frame_source = True
    viewer._video_frame_dirty = True
    viewer._video_frame = mocker.Mock()

    renderer = mocker.Mock()
    renderer.last_video_upload_pre_rotated.return_value = True
    viewer._renderer = renderer

    mock_make_current = mocker.patch.object(viewer, "_make_gl_current")
    mock_done_current = mocker.patch.object(viewer, "_done_gl_current")
    mock_update_cover_scale = mocker.patch.object(viewer, "_update_cover_scale")
    mock_reset_zoom = mocker.patch.object(viewer, "reset_zoom")

    with patch("iPhoto.gui.ui.widgets.gl_image_viewer.widget.sys.platform", "linux"):
        viewer._upload_video_frame_immediately_if_possible()

    renderer.upload_video_frame.assert_called_once()
    mock_make_current.assert_called_once()
    mock_done_current.assert_called_once()
    mock_update_cover_scale.assert_called()
    mock_reset_zoom.assert_not_called()
    assert viewer._video_frame is None
    assert viewer._video_frame_dirty is False
    assert viewer._video_frame_presentation_pending is True


def test_gl_image_viewer_set_video_frame_linux_attempts_immediate_upload(qapp, mocker):
    """set_video_frame should try immediate upload on Linux when GL is ready."""

    viewer = GLImageViewer()
    viewer._gl_initialized = True
    viewer._renderer = mocker.Mock()
    fmt = QVideoFrameFormat(QSize(320, 240), QVideoFrameFormat.PixelFormat.Format_RGBA8888)
    frame = QVideoFrame(fmt)

    mock_upload_now = mocker.patch.object(viewer, "_upload_video_frame_immediately_if_possible")
    mock_update = mocker.patch.object(viewer, "update")

    with patch("iPhoto.gui.ui.widgets.gl_image_viewer.widget.sys.platform", "linux"):
        viewer.set_video_frame(frame, {}, reset_view=False)

    mock_upload_now.assert_called_once()
    mock_update.assert_called_once()


def test_gl_image_viewer_immediate_linux_upload_triggers_deferred_reset(qapp, mocker):
    """Immediate Linux upload should honor pending first-frame reset semantics."""

    viewer = GLImageViewer()
    viewer._gl_initialized = True
    viewer._using_video_frame_source = True
    viewer._video_frame_dirty = True
    viewer._video_frame = mocker.Mock()
    viewer._pending_video_reset_view = True

    renderer = mocker.Mock()
    renderer.last_video_upload_pre_rotated.return_value = False
    viewer._renderer = renderer

    mock_reset_zoom = mocker.patch.object(viewer, "reset_zoom")
    mocker.patch.object(viewer, "_update_cover_scale")
    mocker.patch.object(viewer, "_make_gl_current")
    mocker.patch.object(viewer, "_done_gl_current")

    with patch("iPhoto.gui.ui.widgets.gl_image_viewer.widget.sys.platform", "linux"):
        viewer._upload_video_frame_immediately_if_possible()

    mock_reset_zoom.assert_called_once()
    assert viewer._pending_video_reset_view is False


def test_gl_image_viewer_linux_snapshots_non_packed_frame_to_image(qapp, mocker):
    """Linux should snapshot non-packed video frames to QImage at set_video_frame time."""

    viewer = GLImageViewer()
    frame = mocker.Mock()
    frame.isValid.return_value = True
    frame.toImage.return_value = QImage(64, 32, QImage.Format.Format_RGBA8888)
    frame.pixelFormat.return_value = QVideoFrameFormat.PixelFormat.Format_YUV420P
    fmt = mocker.Mock()
    fmt.frameWidth.return_value = 32
    fmt.frameHeight.return_value = 64
    frame.surfaceFormat.return_value = fmt

    with patch("iPhoto.gui.ui.widgets.gl_image_viewer.widget.sys.platform", "linux"):
        viewer.set_video_frame(frame, {}, reset_view=False)

    assert viewer._pending_video_image is not None
    assert viewer._video_frame is None
    assert viewer._video_frame_dirty is True


def test_gl_image_viewer_upload_pending_video_source_prefers_image_snapshot(qapp, mocker):
    """Pending snapshot image should upload via texture path and clear dirty state."""

    viewer = GLImageViewer()
    viewer._renderer = mocker.Mock()
    viewer._pending_video_image = QImage(40, 20, QImage.Format.Format_RGBA8888)
    viewer._pending_video_image_pre_rotated = True
    viewer._video_frame_dirty = True
    viewer._using_video_frame_source = True

    mock_update_cover_scale = mocker.patch.object(viewer, "_update_cover_scale")

    uploaded = viewer._upload_pending_video_source()

    assert uploaded is True
    viewer._renderer.upload_texture.assert_called_once()
    viewer._renderer.upload_video_frame.assert_not_called()
    assert viewer._video_frame_dirty is False
    assert viewer._pending_video_image is None
    mock_update_cover_scale.assert_called()


def test_playback_mode_with_adjustments_routes_frames_through_adjusted_viewer(qapp, mocker):
    """Playback with non-default adjustments should still feed adjusted preview frames."""

    va = VideoArea()
    va.set_adjusted_preview_enabled(True)
    va.set_adjustments({"Exposure": 0.25, "Crop_W": 0.8})

    frame = mocker.Mock()
    frame.isValid.return_value = True
    mock_set_video_frame = mocker.patch.object(va._edit_viewer, "set_video_frame")

    va._on_video_frame(frame)

    mock_set_video_frame.assert_called_once()
    args, kwargs = mock_set_video_frame.call_args
    assert args[1] == {"Exposure": 0.25, "Crop_W": 0.8}
    assert kwargs["reset_view"] is True


def test_rotate_image_ccw_updates_playback_adjustments_and_replays_last_frame(qapp, mocker):
    """Playback rotation should update current adjustments and refresh the GL frame."""

    va = VideoArea()
    va._current_adjustments = {"Exposure": 0.25}
    last_frame = mocker.Mock()
    last_frame.isValid.return_value = True
    va._last_presented_video_frame = last_frame

    mock_enable_adjusted = mocker.patch.object(va, "set_adjusted_preview_enabled")
    mock_rotate = mocker.patch.object(
        va._edit_viewer,
        "rotate_image_ccw",
        return_value={"Crop_Rotate90": 3.0},
    )
    mock_present = mocker.patch.object(va, "_present_video_frame")

    updates = va.rotate_image_ccw()

    assert updates == {"Crop_Rotate90": 3.0}
    assert va._current_adjustments == {
        "Exposure": 0.25,
        "Crop_Rotate90": 3.0,
    }
    mock_enable_adjusted.assert_called_once_with(True)
    mock_rotate.assert_called_once_with()
    mock_present.assert_called_once_with(last_frame)


def test_rotate_image_ccw_keeps_rotate_only_playback_on_native_renderer(qapp, mocker):
    """Pure playback rotation should stay on the native video renderer path."""

    va = VideoArea()
    va._current_adjustments = {}
    va._adjusted_preview_enabled = False

    mock_enable_adjusted = mocker.patch.object(va, "set_adjusted_preview_enabled")
    mock_set_rotate = mocker.patch.object(va._renderer, "set_user_rotate90_steps")
    mock_renderer_update = mocker.patch.object(va._renderer, "update")
    mock_area_update = mocker.patch.object(va, "update")
    mock_rotate = mocker.patch.object(va._edit_viewer, "rotate_image_ccw")

    updates = va.rotate_image_ccw()

    assert updates == {"Crop_Rotate90": 3.0}
    assert va._current_adjustments == {"Crop_Rotate90": 3.0}
    mock_enable_adjusted.assert_not_called()
    mock_set_rotate.assert_called_once_with(3)
    mock_renderer_update.assert_called_once_with()
    mock_area_update.assert_called_once_with()
    mock_rotate.assert_not_called()


def test_load_video_keeps_rotate_only_adjustments_on_native_renderer(qapp, mocker):
    """Rotate-only sidecars should configure the native renderer instead of GL preview."""

    va = VideoArea()

    mock_clear_frame = mocker.patch.object(va._renderer, "clear_frame")
    mock_set_container_rotation = mocker.patch.object(va._renderer, "set_container_rotation")
    mock_set_linux_hint = mocker.patch.object(va._renderer, "set_linux_180_hint")
    mock_set_user_rotate = mocker.patch.object(va._renderer, "set_user_rotate90_steps")
    mock_set_source = mocker.patch.object(va._player, "setSource")
    mock_set_position = mocker.patch.object(va._player, "setPosition")
    mocker.patch(
        "iPhoto.gui.ui.widgets.video_area.probe_video_rotation",
        return_value=(0, 960, 540),
    )
    mocker.patch(
        "iPhoto.gui.ui.widgets.video_area.get_linux_180_prerotate_hint",
        return_value=False,
    )

    va.begin_load(Path("/fake/video.mp4"), 9)
    va.commit_presentation(
        VideoPresentationState(
            9,
            {"Crop_Rotate90": 3.0},
            None,
            False,
            0,
            960,
            540,
            False,
        )
    )

    assert va.adjusted_preview_enabled() is False
    mock_clear_frame.assert_called_once_with()
    assert mock_set_container_rotation.call_args_list[-1] == call(0, 960, 540)
    assert mock_set_linux_hint.call_args_list[-1] == call(False)
    assert mock_set_user_rotate.call_args_list[-1] == call(3)
    mock_set_source.assert_called_once()
    mock_set_position.assert_called_once_with(0)


def test_view_transform_controller_prefers_render_target_device_size(mocker):
    """Fit-to-view math should use QRhi render-target pixels when available."""

    viewer = mocker.Mock()
    viewer.width.return_value = 100
    viewer.height.return_value = 50
    viewer.devicePixelRatioF.return_value = 2.0

    controller = ViewTransformController(
        viewer,
        texture_size_provider=lambda: (400, 200),
        display_texture_size_provider=lambda: (400, 200),
        device_view_size_provider=lambda: (640.0, 360.0),
        on_zoom_changed=lambda _zoom: None,
    )

    assert controller.get_view_dimensions_device_px() == (640.0, 360.0)
    assert controller.get_effective_scale() == pytest.approx(1.6)


def test_view_transform_controller_emits_transform_callback_on_pan_zoom_and_reset(mocker):
    viewer = mocker.Mock()
    viewer.width.return_value = 200
    viewer.height.return_value = 100
    viewer.devicePixelRatioF.return_value = 1.0
    viewer.update = mocker.Mock()

    transform_events: list[str] = []
    controller = ViewTransformController(
        viewer,
        texture_size_provider=lambda: (400, 200),
        display_texture_size_provider=lambda: (400, 200),
        on_zoom_changed=lambda _zoom: None,
        on_view_transform_changed=lambda: transform_events.append("changed"),
    )

    controller.set_pan_pixels(QPointF(5.0, 6.0))
    controller.set_zoom_factor_direct(1.5)
    controller.reset_zoom()

    assert len(transform_events) == 3


def test_gl_image_viewer_centers_crop_when_framing_disabled(qapp, mocker):
    """Playback-mode resets should recenter the crop without reframing it."""

    viewer = GLImageViewer()
    viewer.set_crop_framing_enabled(False)

    mock_center_crop = mocker.patch.object(viewer, "_center_crop_if_available", return_value=True)
    mock_frame_crop = mocker.patch.object(viewer, "_frame_crop_if_available")
    mock_reset = mocker.patch.object(viewer._transform_controller, "reset_zoom")

    viewer.reset_zoom()

    mock_center_crop.assert_called_once()
    mock_frame_crop.assert_not_called()
    mock_reset.assert_not_called()
    assert viewer._auto_crop_view_locked is False


def test_gl_image_viewer_center_crop_uses_partial_fit_zoom(qapp, mocker):
    """Playback crop centering should apply a moderated crop-fit zoom."""

    viewer = GLImageViewer()
    viewer.set_crop_center_zoom_strength(0.5)
    crop_rect = QRectF(40.0, 30.0, 160.0, 90.0)

    mocker.patch(
        "iPhoto.gui.ui.widgets.gl_image_viewer.crop_viewport.compute_crop_rect_pixels",
        return_value=crop_rect,
    )
    mock_reset = mocker.patch.object(viewer._transform_controller, "reset_zoom")
    mock_fit = mocker.patch.object(
        viewer._transform_controller,
        "compute_texture_rect_fit",
        return_value=(4.0, 2.0),
    )
    mock_zoom = mocker.patch.object(viewer._transform_controller, "set_zoom_factor_direct")
    mock_apply_center = mocker.patch.object(
        viewer._transform_controller,
        "apply_image_center_pixels",
    )

    assert viewer._center_crop_if_available() is True

    mock_reset.assert_called_once()
    mock_fit.assert_called_once_with(crop_rect)
    mock_zoom.assert_called_once_with(2.0)
    mock_apply_center.assert_called_once_with(crop_rect.center())
    assert viewer._auto_crop_center_locked is True


def test_view_transform_compute_texture_rect_fit_uses_cover_when_fill_enabled(qapp):
    """Fill-mode framing should scale crop previews with a cover fit."""

    viewer = GLImageViewer()
    viewer.resize(400, 300)

    controller = viewer._transform_controller
    controller._texture_size_provider = lambda: (200, 100)
    controller._display_texture_size_provider = lambda: (200, 100)

    crop_rect = QRectF(50.0, 0.0, 100.0, 100.0)
    view_width, view_height = controller.get_view_dimensions_device_px()
    base_scale = min(view_width / 200.0, view_height / 100.0)
    expected_fit_scale = min(view_width / 100.0, view_height / 100.0)
    expected_cover_scale = max(view_width / 100.0, view_height / 100.0)

    fit_zoom, fit_scale = controller.compute_texture_rect_fit(crop_rect)
    assert fit_zoom == pytest.approx(expected_fit_scale / base_scale)
    assert fit_scale == pytest.approx(expected_fit_scale)

    controller.set_fill_viewport_enabled(True)
    cover_zoom, cover_scale = controller.compute_texture_rect_fit(crop_rect)
    assert cover_zoom == pytest.approx(expected_cover_scale / base_scale)
    assert cover_scale == pytest.approx(expected_cover_scale)


@pytest.mark.parametrize("qt_first", [False, True])
def test_missing_video_reports_once_per_load_in_either_error_order(qapp, qt_first):
    from iPhoto.errors import AssetNotFoundError
    from iPhoto.gui.coordinators.playback_coordinator import PlaybackCoordinator
    from iPhoto.gui.detail_pipeline import (
        AssetSourceIdentity,
        DetailRenderTransaction,
        PlaybackAsyncToken,
    )
    from iPhoto.gui.detail_render_coordinator import DetailRenderCoordinator

    area = VideoArea()
    coordinator = PlaybackCoordinator.__new__(PlaybackCoordinator)
    coordinator._player_view = Mock(video_area=area)
    coordinator._async_token_is_current = Mock(return_value=True)
    lifecycle = DetailRenderCoordinator()
    coordinator._render_transaction_coordinator = Mock(return_value=lifecycle)
    source = Path("/fake/missing.mov").absolute()
    identity = AssetSourceIdentity.create(source)
    failures = []
    area.mediaLoadFailed.connect(lambda path, message: failures.append((path, message)))
    for generation in (1, 2):
        transaction = DetailRenderTransaction(generation, "id", "video", identity)
        lifecycle.begin(transaction)
        coordinator._detail_render_transaction = transaction
        token = PlaybackAsyncToken.create(
            library_epoch=1, asset_generation=generation, asset_id="id", source_identity=identity,
        )
        coordinator._pending_video_token = token
        area.begin_load(source, generation)
        area._player._media_status = QMediaPlayer.MediaStatus.LoadingMedia
        qt_error = area._error_occurred_handler
        if qt_first:
            qt_error(None, "Qt error")
        coordinator._on_video_preparation_failed(token, AssetNotFoundError("missing"))
        qt_error(None, "late error")
        assert failures == [(source, "Qt error" if qt_first else "missing")] * generation


def test_video_sink_frame_and_old_errors_retire_before_next_source(qapp, mocker):
    mocker.patch.object(video_area_module, "QVideoFrame", QVideoFrame)
    area = VideoArea()
    area.present_video(Path('/first.mov'))
    old_error = area._error_occurred_handler
    failures = []
    area.mediaLoadFailed.connect(lambda *args: failures.append(args))
    clear_sink = mocker.Mock()
    area._video_sink.setVideoFrame = clear_sink
    area.stop()
    assert clear_sink.call_count == 1
    assert not clear_sink.call_args.args[0].isValid()
    area.present_video(Path('/second.mov'))
    old_error(object(), 'retired decoder error')
    assert not failures
    area.stop()


@pytest.mark.parametrize("activate_before_frame", [False, True])
def test_speculative_first_frame_filters_trim_and_promotes_without_source_reload(qapp, mocker, activate_before_frame):
    va = VideoArea(profile_scope="long_press_preview")
    source = Path("/fake/trimmed.mov")
    set_source = mocker.patch.object(va._player, "setSource", wraps=va._player.setSource)
    va.begin_load(source, 41)
    va.commit_presentation(VideoPresentationState(41, {}, (1000, 2500), False, 0, 64, 64, False))
    va.prepare_preview_frame()
    va._player._media_status = QMediaPlayer.MediaStatus.LoadedMedia
    va._on_media_status_changed(QMediaPlayer.MediaStatus.LoadedMedia)
    if sys.platform == "win32":
        assert va._player.active_audio_track == -1
    if activate_before_frame:
        va.activate_preview_playback()
    fmt = QVideoFrameFormat(QSize(64, 64), QVideoFrameFormat.PixelFormat.Format_RGBA8888)
    for start, end in [(968_000, 1_000_000), (2_500_000, 2_532_000)]:
        outside = QVideoFrame(fmt)
        outside.setStartTime(start)
        outside.setEndTime(end)
        va._queue_video_frame(outside, generation=va._media_generation)
        assert va._pending_video_frame is None
    current = QVideoFrame(fmt)
    current.setStartTime(985_000)
    current.setEndTime(1_017_000)
    va._queue_video_frame(current, generation=va._media_generation)
    assert va._pending_video_frame.startTime() == 985_000
    assert va._player.playbackState() == (
        QMediaPlayer.PlaybackState.PlayingState if activate_before_frame
        else QMediaPlayer.PlaybackState.PausedState
    )
    va.activate_preview_playback()
    assert va.is_playing()
    assert set_source.call_count == 1
    old_handler = va._video_frame_handler
    va.stop()
    old_handler(current)
    assert va._pending_video_frame is None and va._last_presented_video_frame is None
    assert not va._video_output_attached and va.current_source() is None


def test_preview_probe_size_is_applied_before_set_source_and_reset_on_retry(qapp):
    area = VideoArea(profile_scope="long_press_preview")
    source = Path("/fake/raw.mov")
    area.begin_load(source, 1, preview_probe_bytes=65536)
    area.stop()
    area.begin_load(source, 1)

    assert area._player.source_probe_sizes == [65536, 65536, -1]
    qapp.processEvents()


@pytest.mark.parametrize("trim,natural,expected", [
    (None, True, []), (None, False, [0]), ((1000, 2500), True, [1000]),
])
def test_early_preview_loads_same_source_and_seeks_only_when_priming(qapp, mocker, trim, natural, expected):
    area = VideoArea(profile_scope="long_press_preview")
    seeks = mocker.patch.object(area._player, "setPosition", wraps=area._player.setPosition)
    opened = []
    area.previewSourceLoaded.connect(opened.append)
    area.begin_load(Path("clip.mov"), 17, early_preview=True)
    area._player._media_status = QMediaPlayer.MediaStatus.LoadedMedia
    area._on_media_status_changed(QMediaPlayer.MediaStatus.LoadedMedia)
    assert opened == [17]
    assert not area.is_playing() and not area._accept_video_frames
    area.commit_presentation(
        VideoPresentationState(17, {}, trim, False, 0, 64, 64, False), preview_natural_start=natural,
    )
    seeks.assert_not_called()
    area.prepare_preview_frame()
    assert [call.args[0] for call in seeks.call_args_list] == expected
    assert area.is_playing()
    assert len(area._player.source_probe_sizes) == 1
    area.stop()


def test_parked_preview_holds_current_frame_until_upload_is_authorized(qapp, mocker):
    area = VideoArea(profile_scope="long_press_preview")
    area.begin_load(Path("/fake/parked.mov"), 41)
    area.commit_presentation(VideoPresentationState(41, {}, None, False, 0, 64, 64, False))
    area.prepare_preview_frame(defer_upload=True)
    update = mocker.patch.object(area.renderer, "update_frame")
    fmt = QVideoFrameFormat(QSize(64, 64), QVideoFrameFormat.PixelFormat.Format_RGBA8888)
    frame = QVideoFrame(fmt)
    area._queue_video_frame(frame)
    qapp.processEvents()
    assert area.has_prepared_preview_frame()
    serial = area._retained_video_content_serial
    update.assert_not_called()

    area.allow_prepared_preview_upload()
    area.allow_prepared_preview_upload()
    update.assert_called_once()
    assert update.call_args.kwargs == {"content_generation": area._media_generation, "content_serial": serial}
    area.stop()
    assert not area.has_prepared_preview_frame()


def test_speculative_trim_does_not_accept_unknown_timestamps(qapp, mocker):
    va = VideoArea(profile_scope="long_press_preview")
    va.begin_load(Path("/fake/unknown.mov"), 42)
    va.commit_presentation(VideoPresentationState(42, {}, (1000, 2500), False, 0, 64, 64, False))
    va.prepare_preview_frame()
    failure = mocker.Mock()
    va.mediaLoadFailed.connect(failure)
    frame = QVideoFrame(QVideoFrameFormat(QSize(64, 64), QVideoFrameFormat.PixelFormat.Format_RGBA8888))
    va._queue_video_frame(frame)
    qapp.processEvents()
    failure.assert_called_once()
    assert va._pending_video_frame is None


def test_queued_native_sink_delivery_is_retired_before_decoder_unload(qapp, mocker):
    from PySide6.QtCore import Qt
    from PySide6.QtMultimedia import QVideoSink as NativeSink
    from iPhoto.gui.ui.widgets.video_area import _VideoFrameDelivery
    va = VideoArea(profile_scope="long_press_preview")
    va._retire_video_frame_delivery()
    delivery = _VideoFrameDelivery(va, va._media_generation)
    va._video_frame_delivery = delivery
    sender = NativeSink()
    sender.videoFrameChanged.connect(delivery.deliver, Qt.ConnectionType.QueuedConnection)
    queued = mocker.patch.object(va, "_queue_video_frame")
    fmt = QVideoFrameFormat(QSize(64, 64), QVideoFrameFormat.PixelFormat.Format_RGBA8888)
    sender.setVideoFrame(QVideoFrame(fmt))
    queued.assert_not_called()
    qapp.processEvents()
    queued.assert_called_once()
    queued.reset_mock()
    sender.setVideoFrame(QVideoFrame(fmt))
    va._retire_video_frame_delivery()
    qapp.processEvents()
    queued.assert_not_called()


def test_native_renderer_initialization_failure_notifies_owner(qapp, mocker):
    from PySide6.QtTest import QSignalSpy
    from iPhoto.gui.ui.widgets import video_renderer_widget as module
    renderer = VideoRendererWidget()
    mocker.patch.object(renderer, "rhi", return_value=object())
    mocker.patch.object(module, "_load_shader", side_effect=RuntimeError("missing shader"))
    failed = QSignalSpy(renderer.renderFailed)
    renderer.initialize(mocker.Mock())
    assert failed.count() == 1 and not renderer._initialized
    renderer.close()


class _PreparedPlayer(QObject):
    verified = Signal(bool)

    def __init__(self, loaded):
        super().__init__()
        self.player = _FakeMediaPlayer()
        self.player._media_status = (QMediaPlayer.MediaStatus.LoadedMedia if loaded
                                     else QMediaPlayer.MediaStatus.LoadingMedia)
        self.player._duration = 3000
        self.player.videoTracks = lambda: [1]
        self.player.audioTracks = lambda: [1]
        self.player.activeAudioTrack = lambda: self.player.active_audio_track
        self.player.isSeekable = lambda: True
        self.sink = _FakeVideoSink()
        self.player.setVideoOutput(self.sink)
        self.cancelled = Mock()
        self.owner = Mock(busy=False)
        self.verify = Mock()
        self.started = self.loaded = time.perf_counter()


@pytest.mark.parametrize("scope", ["detail", "long_press_preview"])
@pytest.mark.parametrize("loaded", [True, False])
def test_adopted_player_waits_for_current_revision_before_trim_and_play(qapp, scope, loaded):
    from iPhoto.domain.video_metadata import VideoOpenPolicy

    area = VideoArea(profile_scope=scope)
    old = area._player
    pair = _PreparedPlayer(loaded)
    area.begin_load(Path("/fake/late.mov"), 17, defer_source=True)
    assert area.open_pending_source(17, VideoOpenPolicy(3000, True), preloaded=pair)
    assert area._player is pair.player and area._video_sink is pair.sink
    assert old._audio_output is None and pair.player._audio_output is area._audio_output
    assert not old.mediaStatusChanged._callbacks
    area.commit_presentation(VideoPresentationState(17, {}, (1000, 2500), False, 0, 64, 64, False))
    preview = scope == "long_press_preview"
    if preview:
        area.prepare_preview_frame()
    else:
        area.play()
    if not loaded:
        pair.verify.assert_not_called()
        pair.player._media_status = QMediaPlayer.MediaStatus.LoadedMedia
        pair.player.mediaStatusChanged.emit(pair.player._media_status)
    pair.verify.assert_called_once()
    assert pair.player.position() == 0 and not area.is_playing()
    pair.verified.emit(True)
    qapp.processEvents()
    assert pair.player.position() == 1000 and area.is_playing() == preview
    assert pair.player.active_audio_track == (-1 if preview else 0)
    assert not pair.player.source_probe_sizes
    area.stop()


def test_preloaded_revision_mismatch_never_decodes_or_replays_audio(qapp):
    from iPhoto.domain.video_metadata import VideoOpenPolicy

    area = VideoArea()
    pair = _PreparedPlayer(True)
    retries = []
    area.fastOpenRetryRequested.connect(lambda *args: retries.append(args))
    area.begin_load(Path("/fake/late.mov"), 17, defer_source=True)
    area.open_pending_source(17, VideoOpenPolicy(3000, True), preloaded=pair)
    area.commit_presentation(VideoPresentationState(17, {}, (1000, 2500), False, 0, 64, 64, False))
    area.play()
    pair.verified.emit(False)
    qapp.processEvents()
    area._fast_open_timeout()
    qapp.processEvents()
    assert retries == [(17, "preload_changed")]
    assert pair.player.position() == 0 and not area.is_playing()
    area.stop()


def test_edit_timeline_info_is_bound_to_committed_source_and_full_duration(qapp):
    area = VideoArea()
    path = Path("/fake/portrait.mov")
    area.begin_load(path, 7)
    area._player.metaData = Mock()
    area._player.metaData.return_value.value.return_value = 59.94
    area._player._duration = 5000
    assert area.edit_timeline_info(path) == (None, 0.0, QSizeF())
    area.commit_presentation(VideoPresentationState(7, {}, (1000, 3000), False, 90, 960, 540, False))
    assert area.edit_timeline_info(path) == (5.0, 59.94, QSizeF(540, 960))
    assert area.edit_timeline_info(path.with_name("other.mov")) == (None, 0.0, QSizeF())
    area.stop()
    assert area.edit_timeline_info(path) == (None, 0.0, QSizeF())


def test_short_click_detaches_only_stopped_loading_preview(qapp):
    area = VideoArea(profile_scope="long_press_preview")
    area.begin_load(Path("/fake/loading.mov"), 17, early_preview=True)
    old, sink, audio = area._player, area._video_sink, area._audio_output
    assert area.take_loading_preview_player(area) is None
    old._media_status = QMediaPlayer.MediaStatus.LoadingMedia
    owner = QObject()
    assert area.take_loading_preview_player(owner) is old
    area.stop()
    assert old._audio_output is None and old._video_output is sink
    assert not old._source.isEmpty()
    assert not old.mediaStatusChanged._callbacks and not sink.videoFrameChanged._callbacks
    assert not area.has_video()
    area.complete_runtime()
    assert area._player is not old and area._video_sink is not sink
    assert area._player._audio_output is audio
    area.begin_load(Path("/fake/new.mov"), 18)
    old.mediaStatusChanged.emit(QMediaPlayer.MediaStatus.LoadedMedia)
    assert area.current_source() == Path("/fake/new.mov") and not area.is_playing()
    area.stop()


def test_loading_adoption_cancel_returns_pair_for_nonblocking_retirement(qapp):
    from iPhoto.domain.video_metadata import VideoOpenPolicy

    area = VideoArea()
    pair = _PreparedPlayer(False)
    area.begin_load(Path("/fake/late.mov"), 17, defer_source=True)
    area.open_pending_source(17, VideoOpenPolicy(3000, True), preloaded=pair)
    area.stop()
    pair.owner.retire.assert_called_once_with(pair)
    assert not pair.player.source_probe_sizes and pair.player._audio_output is None
    assert area._player is not pair.player
    pair.verified.emit(True)
    qapp.processEvents()
    assert not area.is_playing() and not area._fast_open_timer.isActive()


def _open_trial(area, *, trim=None, audio=True, duration=3000):
    from iPhoto.domain.video_metadata import VideoOpenPolicy

    area.begin_load(Path("/fake/late.mov"), 17, defer_source=True)
    assert area._player.source_probe_sizes == []
    player = area._player
    player.videoTracks = lambda: [1]
    player.audioTracks = lambda: [1] if audio else []
    player.activeAudioTrack = lambda: player.active_audio_track
    player.isSeekable = lambda: True
    area.open_pending_source(16)
    area.open_pending_source(17, VideoOpenPolicy(3000, True))
    area.open_pending_source(17)
    assert player.source_probe_sizes == [65536]
    area.commit_presentation(VideoPresentationState(17, {}, trim, False, 0, 64, 64, False))
    if area._profile_scope == "long_press_preview":
        area.prepare_preview_frame()
    else:
        area.play()
    player._duration = duration
    player._media_status = QMediaPlayer.MediaStatus.LoadedMedia
    area._on_media_status_changed(player._media_status)


@pytest.mark.parametrize("scope", ["detail", "long_press_preview"])
@pytest.mark.parametrize("trim", [None, (1000, 2500)])
def test_fast_open_waits_for_tracks_and_seeks_once(qapp, mocker, scope, trim):
    area = VideoArea(profile_scope=scope)
    seeks = mocker.patch.object(area._player, "setPosition", wraps=area._player.setPosition)
    _open_trial(area, trim=trim)
    assert [call.args[0] for call in seeks.call_args_list] == ([] if trim is None else [1000])
    assert area._player.active_audio_track == (-1 if scope == "long_press_preview" else 0)
    assert area.is_playing() == (scope == "long_press_preview")
    fmt = QVideoFrameFormat(QSize(64, 64), QVideoFrameFormat.PixelFormat.Format_RGBA8888)
    frame = QVideoFrame(fmt)
    if trim:
        frame.setStartTime(300000)
        frame.setEndTime(333000)
        area._queue_video_frame(frame)
        assert area._pending_video_frame is None
    frame.setStartTime(990000 if trim else 0)
    frame.setEndTime(1023000 if trim else 33000)
    area._queue_video_frame(frame)
    assert area.is_playing() == (scope == "detail")
    assert area._open_policy is None and not area._fast_open_timer.isActive()
    area.stop()


@pytest.mark.parametrize("failure", ["missing_track", "timeline_mismatch", "load_error", "first_valid_frame_timeout"])
def test_fast_detail_error_requests_one_retry_before_audio(qapp, failure):
    area = VideoArea()
    retries, errors = [], []
    area.fastOpenRetryRequested.connect(lambda *args: retries.append(args))
    area.mediaLoadFailed.connect(lambda *args: errors.append(args))
    _open_trial(area, audio=failure != "missing_track", duration=1000 if failure == "timeline_mismatch" else 3000)
    if failure == "first_valid_frame_timeout":
        area._fast_open_timeout()
    area._on_error_occurred(None, "failed")
    area._fast_open_timeout()
    assert not area.is_playing()
    qapp.processEvents()
    assert not errors and retries == [(17, failure)]
    area.stop()
    area.begin_load(Path("/fake/late.mov"), 17)
    assert area._player.source_probe_sizes[-1] == -1
    area._on_error_occurred(None, "default failed")
    assert errors == [(Path("/fake/late.mov"), "default failed")]
    area.stop()


def test_fast_detail_retry_discarded_after_cancellation(qapp):
    area = VideoArea()
    retries = []
    area.fastOpenRetryRequested.connect(lambda *args: retries.append(args))
    _open_trial(area, audio=False)
    area.stop()
    qapp.processEvents()
    assert not retries


@pytest.mark.parametrize("trim", [None, (0, 2500), (1000, 2500)])
def test_default_detail_profiles_only_the_first_eligible_frame_per_load(qapp, mocker, trim):
    area = VideoArea()
    emit = mocker.patch.object(video_area_module, "emit_detail_event")
    frame = QVideoFrame(QVideoFrameFormat(QSize(64, 64), QVideoFrameFormat.PixelFormat.Format_RGBA8888))
    for generation in (17, 18):
        media = area.begin_load(Path("/fake/default.mp4"), generation)
        area.commit_presentation(VideoPresentationState(generation, {}, trim, False, 0, 64, 64, False))
        emit.reset_mock()
        area._queue_video_frame(frame, generation=media - 1)
        area._queue_video_frame(QVideoFrame())
        frame.setStartTime(0)
        frame.setEndTime(33000)
        if trim and trim[0]:
            area._queue_video_frame(frame)
            frame.setStartTime(990000)
            frame.setEndTime(1023000)
        emit.assert_not_called()
        area._queue_video_frame(frame)
        area._queue_video_frame(frame)
        emit.assert_called_once_with(
            "first_valid_frame_decoded", generation=generation,
            pts_us=frame.startTime(), media_generation=media,
        )
    area.stop()


def test_default_detail_retry_waits_for_loaded_before_trim_seek(qapp, mocker):
    area = VideoArea()
    player = area._player
    seeks = mocker.patch.object(player, "setPosition", wraps=player.setPosition)
    area.begin_load(Path("/fake/edited.mov"), 9)
    player._media_status = QMediaPlayer.MediaStatus.LoadingMedia
    area.commit_presentation(VideoPresentationState(9, {}, (5700, 20000), False, 0, 64, 64, False))
    area.play()
    seeks.assert_not_called()
    assert not area.is_playing()
    player._media_status = QMediaPlayer.MediaStatus.LoadedMedia
    area._on_media_status_changed(player._media_status)
    seeks.assert_called_once_with(5700)
    assert area.is_playing()
    frame = QVideoFrame(QVideoFrameFormat(QSize(64, 64), QVideoFrameFormat.PixelFormat.Format_RGBA8888))
    frame.setStartTime(0)
    frame.setEndTime(16683)
    area._queue_video_frame(frame)
    assert area._pending_video_frame is None
    frame.setStartTime(5689017)
    frame.setEndTime(5705700)
    area._queue_video_frame(frame)
    assert area._pending_video_frame.startTime() == 5689017
    area.stop()
