from __future__ import annotations

import os
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

pytest.importorskip(
    "PySide6", reason="PySide6 is required for preview window tests", exc_type=ImportError
)

from PySide6.QtCore import QCoreApplication, QEvent, QPoint, QPointF, QRect, QSize, QSizeF, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QImage, QPainter, QPixmap, QWheelEvent
from PySide6.QtWidgets import QApplication, QWidget

from iPhoto.domain.video_metadata import FileRevision
from iPhoto.gui.ui.widgets.preview_window import (
    PreviewWindow,
    _RHI_PREVIEW_SHADOW_PADDING,
    _PreviewWheelGuard,
    _RhiPreviewPopup,
)


@pytest.fixture
def qapp():
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app


@pytest.fixture(autouse=True)
def _dispose_native_popups(qapp):
    # Production popups are owned by MainWindow. Tests with parentless shells
    # must retire their native QObject trees before Python cycle collection.
    before = {id(widget) for widget in qapp.topLevelWidgets()}
    yield
    for widget in qapp.topLevelWidgets():
        if id(widget) not in before:
            widget.close()
            widget.deleteLater()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)


class _FakePopupVideoArea(QWidget):
    """Preserve popup layout behavior without starting QtMultimedia."""

    def set_transparent_preview_enabled(
        self,
        enabled: bool,
        *,
        corner_radius: float,
    ) -> None:
        self.transparent_preview = (enabled, corner_radius)

    def stop(self) -> None:
        pass

    def has_video(self) -> bool:
        return False


def test_rhi_popup_resize_preview_includes_shadow_padding(qapp, monkeypatch) -> None:
    del qapp
    monkeypatch.setattr(
        _RhiPreviewPopup,
        "_create_video_area",
        lambda popup: _FakePopupVideoArea(popup._content_frame),
    )
    popup = _RhiPreviewPopup()

    try:
        popup.resize_preview(QSize(320, 180))

        padding = _RHI_PREVIEW_SHADOW_PADDING
        content_rect = QRect(padding, padding, 320, 180)
        assert popup.size() == QSize(320 + 2 * padding, 180 + 2 * padding)
        assert popup._shadow_frame.geometry() == content_rect
        assert popup._content_frame.geometry() == content_rect
        assert not popup._content_frame.mask().isEmpty()
        assert popup._video_area.geometry() == QRect(0, 0, 320, 180)
        assert popup._video_area.parent() is popup._content_frame
        assert popup.testAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        assert popup.mask().isEmpty()
    finally:
        popup.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, True)
        popup.close_preview()
        popup.close()


def _make_rhi_popup_for_show() -> _RhiPreviewPopup:
    # Exercise pure profile decisions without an uninitialised Shiboken QWidget.
    popup = SimpleNamespace()
    popup._render_profile = _RhiPreviewPopup._render_profile
    popup._prepare_video_area_for_profile = lambda profile: (
        _RhiPreviewPopup._prepare_video_area_for_profile(popup, profile)
    )
    popup._video_area = Mock()
    popup._active_render_profile = None
    popup._set_rounding_mode = Mock()
    popup.prepare_media = lambda *a, **k: _RhiPreviewPopup.prepare_media(popup, *a, **k)
    popup.activate_preview = lambda: _RhiPreviewPopup.activate_preview(popup)
    popup.show = Mock()
    popup.raise_ = Mock()
    return popup


def test_rhi_popup_forces_single_adjusted_surface_on_macos() -> None:
    popup = _make_rhi_popup_for_show()
    source = Path("/fake/unedited.mov")

    with patch("iPhoto.gui.ui.widgets.preview_window.sys.platform", "darwin"):
        _RhiPreviewPopup.show_preview(
            popup,
            source,
            adjustments=None,
            trim_range_ms=None,
            adjusted_preview=False,
        )

    popup._video_area.stop.assert_called_once_with()
    popup._video_area.present_video.assert_called_once_with(
        source,
        adjustments=None,
        trim_range_ms=None,
        adjusted_preview=True,
    )
    popup._video_area.activate_preview_playback.assert_called_once_with()


@pytest.mark.parametrize("previous,next_adjusted", [("raw", True), ("edited", False)])
def test_rhi_popup_profile_transition_requires_new_native_shell(previous, next_adjusted):
    popup = _make_rhi_popup_for_show()
    popup._active_render_profile = previous
    with patch("iPhoto.gui.ui.widgets.preview_window.sys.platform", "darwin"):
        with pytest.raises(RuntimeError, match="fresh native popup shell"):
            _RhiPreviewPopup.show_preview(
                popup,
                Path("/fake/v.mov"),
                adjustments={"Exposure": 0.25} if next_adjusted else None,
                trim_range_ms=None,
                adjusted_preview=next_adjusted,
            )
    popup._video_area.present_video.assert_not_called()


def test_rhi_popup_reuses_same_profile_on_macos() -> None:
    popup = _make_rhi_popup_for_show()
    source = Path("/fake/another-raw.mov")
    popup._active_render_profile = _RhiPreviewPopup._PROFILE_RAW
    popup._rebuild_video_area = Mock()

    with patch("iPhoto.gui.ui.widgets.preview_window.sys.platform", "darwin"):
        _RhiPreviewPopup.show_preview(
            popup,
            source,
            adjustments=None,
            trim_range_ms=None,
            adjusted_preview=False,
        )

    popup._rebuild_video_area.assert_not_called()
    popup._video_area.stop.assert_called_once_with()
    popup._video_area.present_video.assert_called_once_with(
        source,
        adjustments=None,
        trim_range_ms=None,
        adjusted_preview=True,
    )


def test_rhi_popup_keeps_plain_surface_off_macos_for_unedited_preview() -> None:
    popup = _make_rhi_popup_for_show()
    source = Path("/fake/unedited.mp4")

    with patch("iPhoto.gui.ui.widgets.preview_window.sys.platform", "linux"):
        _RhiPreviewPopup.show_preview(
            popup,
            source,
            adjustments=None,
            trim_range_ms=None,
            adjusted_preview=False,
        )

    popup._video_area.present_video.assert_called_once_with(
        source,
        adjustments=None,
        trim_range_ms=None,
        adjusted_preview=False,
    )


def test_preview_wheel_guard_blocks_wheel_events(qapp) -> None:
    del qapp
    guard = _PreviewWheelGuard()
    event = QWheelEvent(
        QPointF(12.0, 18.0),
        QPointF(12.0, 18.0),
        QPoint(0, 0),
        QPoint(0, 120),
        Qt.MouseButton.NoButton,
        Qt.KeyboardModifier.NoModifier,
        Qt.ScrollPhase.ScrollUpdate,
        False,
    )
    event.ignore()

    assert guard.eventFilter(Mock(), event) is True
    assert event.isAccepted()


def test_preview_wheel_guard_ignores_non_wheel_events(qapp) -> None:
    del qapp
    guard = _PreviewWheelGuard()
    event = QEvent(QEvent.Type.MouseMove)

    assert guard.eventFilter(Mock(), event) is False


def _prepared_video(*, rotation=0, adjustments=None, trim=None, transfer="bt709"):
    from iPhoto.application.services.video_preparation_service import PreparedVideo
    from iPhoto.domain.video_metadata import VideoMetadata

    return PreparedVideo(
        "asset",
        Path("/fake/v.mov"),
        Path("/fake/v.mov"),
        42,
        99,
        VideoMetadata(rotation, 1920, 1080, False, 2, transfer),
        adjustments or {},
        trim,
        bool(adjustments),
        bool(adjustments) or trim is not None,
    )


def _transaction(prepared, generation=1):
    from iPhoto.gui.detail_pipeline import AssetSourceIdentity, DetailRenderTransaction

    return DetailRenderTransaction(
        generation,
        "asset",
        "video",
        AssetSourceIdentity.create(prepared.media_path),
        workflow="long_press_preview",
    )


def test_preview_construction_and_placeholder_never_create_players(qapp, monkeypatch):
    from iPhoto.gui.ui.widgets import preview_window as module

    monkeypatch.setattr(
        module, "MediaController", Mock(side_effect=AssertionError("eager raster player"))
    )
    monkeypatch.setattr(
        module, "_RhiPreviewPopup", Mock(side_effect=AssertionError("eager GPU player"))
    )
    window = PreviewWindow()
    try:
        window.show_placeholder(None, QRect(20, 20, 100, 80), request_generation=1)
        assert window._media is None and window._rhi_popup is None
        window.close_preview(False)
        assert not window.isVisible()
    finally:
        window.close()


@pytest.mark.parametrize("platform", ["win32", "linux", "darwin"])
def test_prepared_video_defaults_gpu_with_complete_presentation(qapp, monkeypatch, platform):
    from iPhoto.gui.ui.widgets import preview_window as module

    monkeypatch.setattr(module.sys, "platform", platform)
    window = PreviewWindow()
    popup = QWidget()
    popup.resize_preview = lambda size: popup.resize(size)
    popup._shadow_padding = 60
    popup._video_area = Mock()
    popup._video_area.geometry.return_value = QRect(0, 0, 320, 180)
    popup._cover = QWidget(popup)
    popup.prepare_media = Mock()
    popup.activate_preview = Mock()
    popup.close_preview = Mock()
    def ensure(_prepared):
        window._rhi_popup = popup
        if window._requires_gpu_reveal_barrier:
            window._begin_gpu_reveal(popup)

    window._ensure_rhi_popup = ensure
    try:
        prepared = _prepared_video(rotation=180, adjustments={"Exposure": 0.5}, trim=(100, 900))
        window.show_placeholder(None, QRect(20, 20, 100, 80), request_generation=1)
        window.show_prepared(prepared, _transaction(prepared))
        state = popup.prepare_media.call_args.kwargs["presentation_state"]
        assert (state.rotation_cw, state.raw_width, state.raw_height) == (180, 1920, 1080)
        assert state.trim_range_ms == (100, 900)
        assert state.adjustments == {"Exposure": 0.5}
        assert window._using_rhi_popup and window._media is None
        window._gpu_presented(0)
        assert not window._presented
        window._gpu_presented(1)
        if platform == "win32":
            assert not window._presented
            window._on_gpu_content_submitted(popup, 1, 1)
            qapp.processEvents()
            window._on_gpu_composition_submitted(popup)
        assert window._presented and not window.isVisible()
    finally:
        window.close()
        popup.close()


def test_gpu_failure_never_plays_unedited_substitute(qapp):
    window = PreviewWindow()
    try:
        prepared = _prepared_video(adjustments={"Exposure": 0.5})
        window._ensure_rhi_popup = Mock(side_effect=RuntimeError("GPU unavailable"))
        window.show_placeholder(None, request_generation=1)
        window.show_prepared(prepared, _transaction(prepared))
        assert window._media is None
        assert window._unavailable_reported and window.isVisible()
        assert window._placeholder.isVisible()
        assert window._gpu_failed
    finally:
        window.close()


def test_safe_raster_fallback_streams_and_closes_without_player_stop(qapp, monkeypatch):
    monkeypatch.setenv("IPHOTO_PREVIEW_BACKEND", "raster")
    window = PreviewWindow()
    window._media = Mock()
    frame = QWidget(window)
    frame.video_item = Mock()
    window._frame = frame
    try:
        prepared = _prepared_video()
        window.show_placeholder(None, request_generation=1)
        window.show_prepared(prepared, _transaction(prepared))
        window._media.load.assert_called_once_with(prepared.media_path, allow_memory_cache=False)
        window.close_preview(False)
        window._media.unload.assert_called_with(release_video_output=True)
    finally:
        window.close()


def test_raster_loads_without_playing_during_thumbnail_animation(qapp, monkeypatch):
    monkeypatch.setenv("IPHOTO_PREVIEW_BACKEND", "raster")
    window = PreviewWindow()
    window._media = Mock()
    frame = QWidget(window)
    frame.video_item = Mock()
    window._frame = frame
    prepared = _prepared_video()
    try:
        window.show_placeholder(None, request_generation=1, defer_show=True)
        window.prepare_preview(prepared, _transaction(prepared))
        window.activate_preview(1)
        window._media.load.assert_called_once_with(prepared.media_path, allow_memory_cache=False)
        window._media.play.assert_not_called()
        assert frame.isHidden()

        window._finish_animation(1, window._animation_epoch)
        window._media.play.assert_called_once_with()
        assert frame.isVisible()
    finally:
        window.close()


def test_close_timer_and_old_frame_cannot_close_or_present_new_request(qapp):
    window = PreviewWindow()
    try:
        window.show_placeholder(None, request_generation=1)
        window.close_preview(True)
        window.show_placeholder(None, request_generation=2)
        window._close_current_generation()
        assert window.isVisible()
        window.close_preview(False)
        window._gpu_presented(2)
        assert not window._presented
    finally:
        window.close()


def test_shadow_is_not_regenerated_by_video_paints_and_dpr_is_versioned(qapp):
    window = PreviewWindow()
    try:
        window._sync_shadow()
        key = window._shadow_pixmap.cacheKey()
        for _ in range(100):
            window._sync_shadow()
        assert window._shadow_pixmap.cacheKey() == key
        window._corner_radius += 1
        window._sync_shadow()
        assert window._shadow_pixmap.cacheKey() != key
        assert window._shadow_pixmap.devicePixelRatio() == window.devicePixelRatioF()
    finally:
        window.close()


@pytest.mark.parametrize("dpr", [1.25, 2.5])
def test_windows_shadow_reuses_aligned_corners_across_preview_sizes(qapp, monkeypatch, dpr):
    import numpy as np

    from iPhoto.gui.ui.widgets import preview_window as module

    monkeypatch.setattr(module, "sys", SimpleNamespace(platform="win32"))
    owner = QWidget()
    shadow = module._StaticPreviewShadow(owner)
    size = QSize(640, 483)
    stretched = shadow.get(size, 60, 16, dpr).toImage()
    original = shadow._rasterize(size, 60, 16, dpr)
    assert stretched.size() == original.size()
    assert stretched.devicePixelRatio() == dpr
    actual = np.frombuffer(stretched.constBits(), dtype=np.uint8).astype(np.int16)
    expected = np.frombuffer(original.constBits(), dtype=np.uint8)
    assert np.abs(actual - expected).max() <= 8

    template = shadow._template
    shadow.get(QSize(480, 643), 60, 16, dpr)
    assert template is not None and shadow._template is template


def test_macos_profile_switch_replaces_popup_without_reparenting_existing_surface(
    qapp, monkeypatch
):
    from PySide6.QtCore import Signal, QSizeF
    from iPhoto.gui.ui.widgets import preview_window as module

    class Surface(QWidget):
        renderFailed = Signal()

    class Area(QWidget):
        mediaFirstFrameReady = Signal(int)
        mediaLoadFailed = Signal(Path, str)

        def __init__(self, parent):
            super().__init__(parent)
            self.renderer = Surface(self)
            self.edit_viewer = Surface(self)

    class Popup(QWidget):
        displaySizeChanged = Signal(QSizeF)
        _render_profile = _RhiPreviewPopup._render_profile

        def __init__(self, parent):
            super().__init__(parent)
            self._content_frame = QWidget(self)
            self._video_area = Area(self._content_frame)
            self._active_render_profile = None
            self.closed = 0

        def close_preview(self):
            self.closed += 1

    monkeypatch.setattr(module, "_RhiPreviewPopup", Popup)
    monkeypatch.setattr(module.sys, "platform", "darwin")
    window = PreviewWindow()
    raw = _prepared_video()
    edited = _prepared_video(adjustments={"Exposure": 0.5})
    window._ensure_rhi_popup(raw)
    old = window._rhi_popup
    old_parent = old._video_area.parent()
    old._active_render_profile = "raw"
    window._ensure_rhi_popup(edited)
    assert window._rhi_popup is not old
    assert old.closed == 1
    assert old._video_area.parent() is old_parent
    assert window._rhi_popup._video_area.parent() is window._rhi_popup._content_frame
    window._rhi_popup._active_render_profile = "edited"
    window.close()


def test_rhi_and_raster_shadow_reuse_the_same_static_blur_contract(qapp):
    from iPhoto.gui.ui.widgets.preview_window import _StaticPreviewShadow

    owner = QWidget()
    cache = _StaticPreviewShadow(owner)
    first = cache.get(QSize(320, 180), 60, 12, 1.0)
    for _ in range(100):
        assert cache.get(QSize(320, 180), 60, 12, 1.0).cacheKey() == first.cacheKey()
    assert cache.generations == 1
    assert owner.graphicsEffect() is None
    high_dpi = cache.get(QSize(320, 180), 60, 12, 2.0)
    assert cache.generations == 2 and high_dpi.devicePixelRatio() == 2.0
    owner.close()


@pytest.fixture
def windows_preview(qapp, monkeypatch):
    from iPhoto.gui.ui.widgets import preview_window as module

    class Surface(QWidget):
        renderFailed = Signal()

    class Area(QWidget):
        mediaFirstFrameReady = Signal(int)
        mediaLoadFailed = Signal(Path, str)
        surfaceFrameSubmitted = Signal(int, int)
        surfaceCompositionSubmitted = Signal()
        surfaceInvalidated = Signal(int, int)

        def __init__(self, parent):
            super().__init__(parent)
            self.renderer = Surface(self)
            self.edit_viewer = Surface(self)
            self.active_surface = self.renderer
            self.request_active_surface_update = Mock()
            self.activate_preview_playback = Mock()

        def video_view(self):
            return self.active_surface

    class Popup(QWidget):
        displaySizeChanged = Signal(object)
        _render_profile = _RhiPreviewPopup._render_profile
        _shadow_padding = 60

        def __init__(self, parent):
            super().__init__(parent)
            self._content_frame = QWidget(self)
            self._video_area = Area(self._content_frame)
            self._active_render_profile = None
            self.opacity_at_load = None

        def resize_preview(self, size):
            self.resize(size)

        def prepare_media(self, *args, **kwargs):
            self.opacity_at_load = self.windowOpacity()

        def activate_preview(self):
            self.show()

        def close_preview(self):
            self.hide()

    monkeypatch.setattr(module, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(module, "_RhiPreviewPopup", Popup)
    window = PreviewWindow()
    prepared = _prepared_video()
    window.show_placeholder(None, request_generation=1, defer_show=True)
    window.show_prepared(prepared, _transaction(prepared))
    yield window, window._rhi_popup, prepared
    window.close()


def _submit_and_compose(qapp, area, generation, serial):
    area.surfaceFrameSubmitted.emit(generation, serial)
    area.surfaceCompositionSubmitted.emit()
    qapp.processEvents()
    area.surfaceCompositionSubmitted.emit()


@pytest.mark.parametrize("event", ["timeout", "error", "cancelled"])
def test_limited_preview_probe_retries_once_for_the_current_press(qapp, windows_preview, event):
    window, popup, prepared = windows_preview
    popup.prepare_media = Mock()
    prepared = replace(prepared, preview_header_verified=True)
    window.prepare_preview(prepared, _transaction(prepared))
    assert popup.prepare_media.call_args.kwargs["preview_probe_bytes"] == 65536

    if event == "timeout":
        window._limited_probe_timeout()
    else:
        window._media_failed(prepared.media_path, "test failure")
        if event == "cancelled":
            window.close_preview(False)
        qapp.processEvents()
    window._limited_probe_timeout()

    if event == "cancelled":
        assert popup.prepare_media.call_count == 1
    else:
        assert popup.prepare_media.call_count == 2
        assert "preview_probe_bytes" not in popup.prepare_media.call_args.kwargs


def test_versioned_limited_probe_retires_before_revalidation_and_retry(windows_preview):
    window, popup, prepared = windows_preview
    popup.prepare_media = Mock()
    popup._video_area.stop = Mock()
    requested = Mock()
    window.previewRetryNeedsVerification.connect(requested)
    window._request_is_current = lambda generation: generation == 1
    prepared = replace(prepared, preview_header_verified=True, source_revision=FileRevision(42, 99, 100, 1, 2))
    window.prepare_preview(prepared, _transaction(prepared))
    window._limited_probe_timeout()
    popup._video_area.stop.assert_called_once()
    requested.assert_called_once_with(1)
    assert popup.prepare_media.call_count == 1
    assert not window.resume_verified_retry(2, prepared)
    assert window.resume_verified_retry(1, prepared)
    assert popup.prepare_media.call_count == 2
    assert "preview_probe_bytes" not in popup.prepare_media.call_args.kwargs
    assert not window.resume_verified_retry(1, prepared)


def test_next_preview_waits_for_the_threaded_source_to_clear(qapp, windows_preview):
    window, popup, prepared = windows_preview
    popup.prepare_media = Mock()
    playback = SimpleNamespace(busy=True, source_generation=1, stop=Mock())
    window._threaded_playback = playback
    closed = Mock()
    window.previewClosed.connect(closed)
    window.close_preview(False)
    playback.stop.assert_called_once()
    closed.assert_not_called()

    transaction = replace(_transaction(prepared), generation=2)
    window.show_placeholder(None, request_generation=2, defer_show=True)
    window.prepare_preview(prepared, transaction)
    popup.prepare_media.assert_not_called()

    playback.busy = False
    playback.source_generation = None
    window._threaded_playback_idle()
    closed.assert_called_once_with(1)
    popup.prepare_media.assert_called_once()
    assert popup.prepare_media.call_args.kwargs["presentation_state"].generation == 2
    window._threaded_playback = None


def test_threaded_failure_restarts_on_the_local_player_after_retirement(windows_preview):
    window, popup, prepared = windows_preview
    popup.prepare_media = Mock()
    popup._video_area.stop = Mock()
    playback = SimpleNamespace(busy=True, source_generation=1, stop=Mock())
    window._threaded_playback = playback
    window._threaded_playback_failed(1, "frame_mapping")
    popup._video_area.stop.assert_called_once()
    popup.prepare_media.assert_not_called()

    playback.busy = False
    playback.source_generation = None
    window._threaded_playback_idle()
    popup.prepare_media.assert_called_once()
    assert popup.prepare_media.call_args.args == (prepared.media_path,)
    assert "threaded_preview" not in popup.prepare_media.call_args.kwargs
    assert "preview_probe_bytes" not in popup.prepare_media.call_args.kwargs
    window._threaded_playback = None


def test_preview_layout_uses_current_decoder_frame_size(windows_preview):
    window, popup, _prepared = windows_preview
    popup._video_area.prepared_frame_display_size = Mock(return_value=QSizeF(72, 128))

    window._frame_prepared(popup, 0)
    assert window._content_size.width() > window._content_size.height()

    window._frame_prepared(popup, 1)
    assert window._content_size.width() < window._content_size.height()


def test_windows_reveal_waits_for_current_content_and_later_composition(qapp, windows_preview):
    window, popup, _prepared = windows_preview
    area = popup._video_area
    presented = Mock()
    window.mediaPresented.connect(presented)
    assert popup.opacity_at_load == 0.0
    assert popup._cover.isHidden()
    area.mediaFirstFrameReady.emit(1)
    area.surfaceFrameSubmitted.emit(0, 7)
    area.surfaceFrameSubmitted.emit(1, 0)
    area.surfaceCompositionSubmitted.emit()
    qapp.processEvents()
    assert popup.windowOpacity() == 0.0
    area.request_active_surface_update.assert_not_called()

    area.surfaceFrameSubmitted.emit(1, 7)
    area.surfaceCompositionSubmitted.emit()
    assert popup.windowOpacity() == 0.0
    qapp.processEvents()
    area.request_active_surface_update.assert_called_once_with()
    # More decoded frames cannot continually re-arm and starve the reveal.
    area.surfaceFrameSubmitted.emit(1, 8)
    assert window._gpu_reveal_submission[2] == 7
    assert popup.windowOpacity() == 0.0
    area.surfaceCompositionSubmitted.emit()
    assert popup.windowOpacity() == 1.0
    assert popup._cover.isHidden() and not window._first_frame_timer.isActive()
    presented.assert_called_once_with(1)
    _submit_and_compose(qapp, area, 1, 9)
    presented.assert_called_once_with(1)


def test_windows_composition_cannot_reveal_an_invalidated_library_request(qapp, windows_preview):
    window, popup, _prepared = windows_preview
    presented = Mock()
    window.mediaPresented.connect(presented)
    window._request_is_current = lambda _generation: False
    _submit_and_compose(qapp, popup._video_area, 1, 7)
    assert popup.windowOpacity() == 0.0
    presented.assert_not_called()


def test_windows_new_request_expires_queued_old_reveal(qapp, windows_preview):
    window, popup, prepared = windows_preview
    area = popup._video_area
    area.surfaceFrameSubmitted.emit(1, 1)
    window.close_preview(True)
    window.show_placeholder(None, request_generation=2, defer_show=True)
    window.show_prepared(prepared, _transaction(prepared, generation=2))
    area.surfaceFrameSubmitted.emit(1, 2)
    area.surfaceCompositionSubmitted.emit()
    qapp.processEvents()
    assert popup.windowOpacity() == 0.0
    assert not window._presented
    area.request_active_surface_update.assert_not_called()
    _submit_and_compose(qapp, area, 2, 1)
    assert popup.windowOpacity() == 1.0


@pytest.mark.parametrize("delayed", [True, False])
def test_windows_close_cannot_be_undone_by_submissions(qapp, windows_preview, delayed):
    window, popup, _prepared = windows_preview
    area = popup._video_area
    area.surfaceFrameSubmitted.emit(1, 1)
    qapp.processEvents()
    window.close_preview(delayed)
    _submit_and_compose(qapp, area, 1, 2)
    assert not window._presented
    assert popup.windowOpacity() == 0.0


def test_windows_surface_change_restarts_reveal(qapp, windows_preview):
    window, popup, _prepared = windows_preview
    area = popup._video_area
    area.surfaceFrameSubmitted.emit(1, 1)
    qapp.processEvents()
    area.active_surface = area.edit_viewer
    area.surfaceCompositionSubmitted.emit()
    assert popup.windowOpacity() == 0.0
    _submit_and_compose(qapp, area, 1, 2)
    assert popup.windowOpacity() == 1.0


def test_windows_resource_recovery_conceals_then_resubmits_without_second_presentation(
    qapp, windows_preview
):
    window, popup, _prepared = windows_preview
    area = popup._video_area
    presented = Mock()
    window.mediaPresented.connect(presented)
    _submit_and_compose(qapp, area, 1, 7)
    area.surfaceInvalidated.emit(1, 7)
    assert popup.windowOpacity() == 0.0
    assert window._first_frame_timer.isActive()
    _submit_and_compose(qapp, area, 1, 6)
    assert popup.windowOpacity() == 0.0
    _submit_and_compose(qapp, area, 1, 7)
    assert popup.windowOpacity() == 1.0
    presented.assert_called_once_with(1)


def test_windows_resource_invalidation_expires_pending_arm(qapp, windows_preview):
    window, popup, _prepared = windows_preview
    area = popup._video_area
    area.surfaceFrameSubmitted.emit(1, 7)
    area.surfaceInvalidated.emit(1, 7)
    qapp.processEvents()
    area.surfaceCompositionSubmitted.emit()
    assert popup.windowOpacity() == 0.0
    area.request_active_surface_update.assert_not_called()
    _submit_and_compose(qapp, area, 1, 7)
    assert popup.windowOpacity() == 1.0


def test_windows_resource_recovery_timeout_keeps_current_thumbnail(qapp, windows_preview):
    window, popup, _prepared = windows_preview
    area = popup._video_area
    _submit_and_compose(qapp, area, 1, 7)
    area.surfaceInvalidated.emit(1, 7)
    window._first_frame_timeout()
    area.surfaceFrameSubmitted.emit(1, 7)
    area.surfaceCompositionSubmitted.emit()
    qapp.processEvents()
    assert popup.windowOpacity() == 0.0 and not popup.isVisible()
    assert window._placeholder.isVisible() and window._unavailable_reported


def test_windows_old_popup_callbacks_cannot_touch_active_preview(qapp, windows_preview):
    window, popup, _prepared = windows_preview
    old = QWidget()
    window._on_gpu_content_submitted(old, 1, 1)
    window._on_gpu_surface_invalidated(old, 1, 1)
    window._on_gpu_composition_submitted(old)
    qapp.processEvents()
    assert popup.windowOpacity() == 0.0
    assert window._gpu_reveal_submission is None
    _submit_and_compose(qapp, popup._video_area, 1, 1)
    window._on_gpu_surface_invalidated(old, 1, 1)
    assert popup.windowOpacity() == 1.0


def test_windows_queued_render_failure_cannot_fail_next_request(qapp, windows_preview):
    window, popup, prepared = windows_preview
    failure = Mock()
    window._gpu_failure = failure
    popup._video_area.renderer.renderFailed.emit()
    window.close_preview(False)
    window.show_placeholder(None, request_generation=2, defer_show=True)
    window.show_prepared(prepared, _transaction(prepared, generation=2))
    qapp.processEvents()
    failure.assert_not_called()
    popup._video_area.renderer.renderFailed.emit()
    qapp.processEvents()
    failure.assert_called_once_with()


def test_windows_feedback_starts_at_anchor_with_stale_hidden_native_position(qapp, monkeypatch):
    from iPhoto.gui.ui.widgets import preview_window as module

    monkeypatch.setattr(module, "sys", SimpleNamespace(platform="win32"))
    window = PreviewWindow()
    anchor = QRect(180, 160, 80, 60)
    window.show_placeholder(None, anchor, request_generation=1, defer_show=True)
    old_origin = window.geometry().topLeft() + QPoint(80, 140)

    def map_from_global(point):
        origin = old_origin if window.isHidden() else window.geometry().topLeft()
        return point - origin

    monkeypatch.setattr(window, "mapFromGlobal", map_from_global)
    window.activate_preview(1)

    assert window._placeholder.geometry().translated(window.geometry().topLeft()) == anchor
    assert window._placeholder.geometry() == window._feedback_rect(window).toAlignedRect()


def test_windows_feedback_reveal_rejects_an_earlier_request_paint(qapp, monkeypatch):
    from iPhoto.gui.ui.widgets import preview_window as module

    monkeypatch.setattr(module, "sys", SimpleNamespace(platform="win32"))
    window = PreviewWindow()
    window._placeholder.painted.disconnect(window._placeholder_painted)
    window.show_placeholder(None, request_generation=1, defer_show=True)
    window.activate_preview(1)
    window._placeholder_painted()
    assert window.windowOpacity() == 0.0 and not window._feedback_painted
    assert not window._windows_feedback_timer.isActive()

    window.close_preview(False)
    window.show_placeholder(None, request_generation=2, defer_show=True)
    window.activate_preview(2)
    qapp.processEvents()
    assert window.windowOpacity() == 0.0 and not window._feedback_painted
    assert not window._windows_feedback_timer.isActive()

    window._placeholder_painted()
    assert window.windowOpacity() == 0.0 and not window._feedback_painted
    qapp.processEvents()
    assert window.windowOpacity() == 1.0 and window._feedback_painted
    assert window._windows_feedback_timer.isActive()


def test_windows_late_gui_tick_keeps_intermediate_animation_frames(qapp, monkeypatch):
    from iPhoto.gui.ui.widgets import preview_window as module

    monkeypatch.setattr(module, "sys", SimpleNamespace(platform="win32"))
    window = PreviewWindow()
    window._feedback_clock = Mock()
    # One late tick would finish a wall-clock animation before its next paint.
    window._feedback_clock.restart.return_value = 250
    window.show_placeholder(None, QRect(180, 160, 80, 60), request_generation=1, defer_show=True)
    window.activate_preview(1)
    window._placeholder_painted()
    qapp.processEvents()

    assert window._windows_feedback_timer.isActive()
    start = window._placeholder.width()
    window._step_windows_feedback()
    assert start < window._placeholder.width() < window._content_size.width()
    assert not window._animation_complete
    intermediate = window._placeholder.width()
    window._step_windows_feedback()
    assert window._placeholder.width() == intermediate
    window._windows_feedback_timer.stop()
    window.repaint()
    window._step_windows_feedback()
    assert window._placeholder.width() > intermediate

    window.close_preview(False)
    assert not window._windows_feedback_timer.isActive()


@pytest.mark.parametrize("thumbnail_size", [QSize(240, 80), QSize(80, 240)])
def test_windows_feedback_paints_centered_thumbnail_crop_at_high_dpi(
    qapp, monkeypatch, thumbnail_size
):
    from iPhoto.gui.ui.widgets import preview_window as module

    monkeypatch.setattr(module, "sys", SimpleNamespace(platform="win32"))
    thumbnail = QPixmap(thumbnail_size)
    thumbnail.fill(QColor("red"))
    center_crop = QRect(0, 0, 80, 80)
    center_crop.moveCenter(thumbnail.rect().center())
    painter = QPainter(thumbnail)
    painter.fillRect(center_crop, QColor("lime"))
    painter.end()
    thumbnail.setDevicePixelRatio(2.0)
    placeholder = module._PreviewPlaceholder()
    placeholder.resize(100, 100)
    placeholder.pixmap = thumbnail

    image = QImage(250, 250, QImage.Format.Format_ARGB32_Premultiplied)
    image.setDevicePixelRatio(2.5)
    image.fill(Qt.GlobalColor.transparent)
    placeholder.render(image)

    assert image.pixelColor(50, 50) == QColor("lime")
    assert image.pixelColor(200, 200) == QColor("lime")


def test_windows_feedback_is_visible_while_gpu_waits_and_handoff_waits_for_animation(qapp, windows_preview):
    window, popup, prepared = windows_preview
    window.close_preview(False)
    window.show_placeholder(None, request_generation=2, defer_show=True)
    window.prepare_preview(prepared, _transaction(prepared, generation=2))
    resume = popup._video_area.activate_preview_playback
    popup.activate_preview = Mock(wraps=popup.activate_preview)
    presented = Mock()
    window.mediaPresented.connect(presented)
    window.activate_preview(2)
    assert window.isVisible() and popup.windowOpacity() == 0
    assert not window._animation_complete
    window._placeholder_painted()
    qapp.processEvents()
    assert window._feedback_painted
    popup.activate_preview.assert_not_called()
    assert popup.isHidden()
    assert popup.windowOpacity() == 0 and not window._presented
    presented.assert_not_called()
    resume.assert_not_called()
    window._finish_animation(2, window._animation_epoch)
    qapp.processEvents()
    popup.activate_preview.assert_called_once_with()
    assert popup.windowOpacity() == 0 and window.isVisible()
    _submit_and_compose(qapp, popup._video_area, 2, 1)
    assert popup.windowOpacity() == 1 and not window.isVisible()
    resume.assert_called_once_with()
    presented.assert_called_once_with(2)


def test_windows_late_metadata_primes_video_without_resizing_the_animation(qapp, windows_preview):
    window, popup, prepared = windows_preview
    popup.prepare_media = Mock()
    prepared = replace(prepared, metadata=replace(prepared.metadata, raw_width=240, raw_height=320))
    window.show_placeholder(None, request_generation=2, defer_show=True)
    window.activate_preview(2)
    before = window.geometry()
    window.prepare_preview(prepared, _transaction(prepared, generation=2))
    popup.prepare_media.assert_called_once()
    assert window.geometry() == before
    assert window._content_size.width() > window._content_size.height()

    window._placeholder_painted()
    qapp.processEvents()
    window._finish_animation(2, window._animation_epoch)
    assert window._content_size.width() < window._content_size.height()


@pytest.mark.parametrize("rotation", [0, 90])
def test_windows_square_thumbnail_animates_to_the_video_aspect(qapp, windows_preview, rotation):
    window, popup, prepared = windows_preview
    prepared = replace(prepared, metadata=replace(prepared.metadata, rotation_cw=rotation))
    width, height = prepared.metadata.display_size
    thumbnail = QPixmap(512, 512)
    thumbnail.fill(QColor("green"))
    anchor = QRect(80, 80, 160, 160)
    window.show_placeholder(
        thumbnail, anchor, request_generation=2, defer_show=True,
        aspect_ratio_hint=width / height,
    )
    window.activate_preview(2)
    expected_size = QSize(640, 360) if rotation == 0 else QSize(360, 640)
    assert window._content_size == expected_size

    window._placeholder_painted()
    qapp.processEvents()
    window._finish_animation(2, window._animation_epoch)
    feedback_geometry = window.geometry()
    assert window._placeholder.size() == expected_size

    window.prepare_preview(prepared, _transaction(prepared, generation=2))
    popup._video_area.prepared_frame_display_size = Mock(return_value=QSizeF(width, height))
    window._frame_prepared(popup, 2)

    assert window.geometry() == feedback_geometry
    assert window._placeholder.size() == expected_size


@pytest.fixture
def windows_parked_preview(qapp, windows_preview, monkeypatch):
    window, popup, prepared = windows_preview
    area = popup._video_area
    area.has_video = Mock(return_value=True)
    area.stop = Mock()
    area.adjusted_preview_enabled = Mock(return_value=False)
    area.has_prepared_preview_frame = Mock(return_value=True)
    area.allow_prepared_preview_upload = Mock()
    popup._active_render_profile = "raw"
    padding = 2 * popup._shadow_padding
    monkeypatch.setattr(popup, "resize_preview", lambda size: popup.resize(size + QSize(padding, padding)))
    window._apply_layout_for_anchor()
    qapp.processEvents()
    _submit_and_compose(qapp, area, 1, 1)
    assert window._presented

    window._park_timer = QTimer(window)
    window._park_timer.setSingleShot(True)
    window._park_timer.setInterval(2000)
    window._park_timer.timeout.connect(window._hide_parked_preview)
    window.close_preview()
    window._close_current_generation()
    area.stop.assert_called_once()
    assert popup.isVisible() and popup.windowOpacity() == 0.0
    assert window._park_timer.isActive()
    return window, popup, prepared


def test_compatible_parked_preview_submits_only_after_confirmation(qapp, windows_parked_preview):
    window, popup, prepared = windows_parked_preview
    area = popup._video_area
    popup.activate_preview = Mock()
    popup.prepare_media = Mock()
    presented = Mock()
    window.mediaPresented.connect(presented)
    window.show_placeholder(None, request_generation=2, defer_show=True)
    window.prepare_preview(prepared, _transaction(prepared, generation=2))
    qapp.processEvents()
    assert popup.prepare_media.call_args.kwargs["defer_upload"]
    area.allow_prepared_preview_upload.assert_not_called()

    window.activate_preview(2)
    window._placeholder_painted()
    qapp.processEvents()
    window._windows_feedback_timer.stop()
    qapp.processEvents()
    popup.activate_preview.assert_not_called()
    area.allow_prepared_preview_upload.assert_called_once_with()
    _submit_and_compose(qapp, area, 1, 2)
    assert window._gpu_ready_generation is None
    _submit_and_compose(qapp, area, 2, 1)
    assert window._gpu_ready_generation == 2
    assert popup.windowOpacity() == 0.0
    presented.assert_not_called()

    window._finish_animation(2, window._animation_epoch)
    assert popup.windowOpacity() == 1.0 and window._parked_preview is None
    presented.assert_called_once_with(2)


@pytest.mark.parametrize("reason", ["size", "screen", "scale", "profile", "cancel", "expiry"])
def test_windows_parked_preview_retires_when_incompatible_or_idle(windows_parked_preview, reason, monkeypatch):
    window, popup, prepared = windows_parked_preview
    if reason == "cancel":
        window.close_preview(False)
    elif reason == "expiry":
        window._park_timer.timeout.emit()
    else:
        if reason == "size":
            prepared = replace(prepared, metadata=replace(prepared.metadata, raw_width=240, raw_height=320))
        elif reason == "screen":
            other_screen = SimpleNamespace(availableGeometry=window.screen().availableGeometry)
            monkeypatch.setattr(window, "_anchor_screen", lambda: other_screen)
        elif reason == "scale":
            window._parked_preview.dpr += 0.25
        else:
            prepared = replace(prepared, adjusted_preview=True)
        window.show_placeholder(None, request_generation=2, defer_show=True)
        window.prepare_preview(prepared, _transaction(prepared, generation=2))
    assert window._parked_preview is None and popup.isHidden()
    assert not window._park_timer.isActive()


def test_old_animation_completion_cannot_reveal_new_media(qapp, windows_preview):
    window, popup, prepared = windows_preview
    popup._video_area.activate_preview_playback = Mock()
    window.activate_preview(1)
    epoch = window._animation_epoch
    window.close_preview(False)
    window.show_placeholder(None, request_generation=2, defer_show=True)
    window.prepare_preview(prepared, _transaction(prepared, generation=2))
    window.activate_preview(2)
    window._finish_animation(1, epoch)
    assert not window._animation_complete
    assert popup.windowOpacity() == 0 and not window._presented


def test_linux_gpu_tool_waits_for_thumbnail_animation(qapp, monkeypatch):
    from iPhoto.gui.ui.widgets import preview_window as module

    monkeypatch.setattr(module, "sys", SimpleNamespace(platform="linux"))
    window = PreviewWindow()
    popup = Mock()
    window._rhi_popup = popup
    window._request_generation = 1
    window._prepared = _prepared_video()
    window._using_rhi_popup = window._activated = True
    window._feedback_started = window._feedback_painted = True
    window._feedback_host = window
    window._animation_complete = False
    try:
        window._maybe_start_gpu()
        qapp.processEvents()
        popup.activate_preview.assert_not_called()

        window._finish_animation(1, window._animation_epoch)
        qapp.processEvents()
        popup.activate_preview.assert_called_once_with()
        assert not window._presented
    finally:
        window.close()


def test_macos_feedback_uses_one_prepared_native_shell_even_when_metadata_is_late(qapp, monkeypatch):
    from iPhoto.gui.ui.widgets import preview_window as module
    monkeypatch.setattr(module, "sys", SimpleNamespace(platform="darwin"))
    window = PreviewWindow()
    try:
        window._ensure_rhi_popup(_prepared_video())
        previous = window._rhi_popup
        previous._active_render_profile = "raw"
        window.show_placeholder(None, QRect(100, 100, 120, 80), request_generation=1, defer_show=True)
        window.activate_preview(1)
        popup = window._rhi_popup
        assert popup is not previous and previous.isHidden()
        assert popup is window._feedback_host and popup.isVisible()
        assert not window.isVisible() and popup._video_area.isHidden()
        popup.prepare_media = Mock()
        popup._video_area.activate_preview_playback = Mock()
        prepared = _prepared_video(adjustments={"Exposure": 0.5})
        window.prepare_preview(prepared, _transaction(prepared))
        assert window._rhi_popup is popup
        assert popup._video_area.isHidden()
        assert window._frame is None
    finally:
        window.close()
        qapp.processEvents()


def test_raster_late_paint_and_error_cannot_revive_released_preview(qapp):
    window = PreviewWindow()
    try:
        window.show_placeholder(None, request_generation=1)
        window._prepared = _prepared_video()
        failed = Mock()
        window.previewUnavailable.connect(failed)
        window.close_preview(True)
        window._raster_presented(1)
        window._raster_failed("late error", 1)
        assert not window._presented
        failed.assert_not_called()
    finally:
        window.close()


def test_gpu_failure_before_multimedia_completion_keeps_thumbnail_host(qapp):
    window = PreviewWindow()
    popup = QWidget()
    area = SimpleNamespace(_runtime_ready=False, has_video=Mock(return_value=False),
                           stop=Mock(), hide=Mock())
    popup._video_area = area
    window._rhi_popup = window._feedback_host = popup
    window._prepared = _prepared_video()
    window._fallback = Mock()
    try:
        window._gpu_failure()
        area.stop.assert_not_called()
        window._fallback.assert_called_once()
        assert window._rhi_popup is popup
    finally:
        window.close()
        popup.close()


def test_macos_unexposed_speculation_can_rebind_before_native_profile_activation():
    popup = _make_rhi_popup_for_show()
    with patch("iPhoto.gui.ui.widgets.preview_window.sys.platform", "darwin"):
        assert not popup._prepare_video_area_for_profile("raw")
        assert popup._active_render_profile is None
        assert not popup._prepare_video_area_for_profile("edited")
        assert popup._active_render_profile is None
        _RhiPreviewPopup.activate_preview(popup)
        assert popup._active_render_profile == "edited"
        with pytest.raises(RuntimeError, match="fresh native popup shell"):
            popup._prepare_video_area_for_profile("raw")


def test_fast_edited_preview_retries_without_hiding_single_surface(windows_preview, monkeypatch):
    from iPhoto.domain.video_metadata import FileRevision, VideoOpenPolicy
    from iPhoto.gui import video_open

    window, popup, prepared = windows_preview
    monkeypatch.setattr(window, "_requires_gpu_reveal_barrier", False)
    popup.prepare_media = Mock()
    popup._video_area.stop = Mock()
    popup.setWindowOpacity = Mock()
    prepared = replace(
        prepared, open_policy=VideoOpenPolicy(2000, True), source_revision=FileRevision(42, 99, 101, 2, 3),
        trim_range_ms=(750, 1500), adjusted_preview=True, adjustments={"Exposure": 0.3},
    )
    key = video_open.probe_key(prepared.media_path, prepared.source_revision)
    try:
        window._request_is_current = lambda generation: generation == 1
        window.prepare_preview(prepared, _transaction(prepared))
        options = popup.prepare_media.call_args.kwargs
        assert options["preview_probe_bytes"] == 65536
        assert options["presentation_state"].open_policy == prepared.open_policy
        window._limited_probe_timeout()
        assert key in video_open.probe_failures
        assert window.resume_verified_retry(1, prepared)
        options = popup.prepare_media.call_args.kwargs
        assert "preview_probe_bytes" not in options and options["presentation_state"].open_policy is None
        assert options["trim_range_ms"] == (750, 1500)
        assert options["adjustments"] == {"Exposure": 0.3}
        popup.setWindowOpacity.assert_not_called()
    finally:
        video_open.probe_failures.pop(key, None)
