"""Lightweight floating window that previews a video asset."""

from __future__ import annotations

from pathlib import Path
from dataclasses import replace
import os
import logging
import sys
import weakref
from typing import Callable, Mapping, Optional

from PySide6.QtCore import QEasingCurve, QVariantAnimation, QEvent, QObject, QPoint, QRect, QRectF, QSize, QSizeF, Qt, QTimer, Signal
from PySide6.QtGui import (
    QColor,
    QGuiApplication,
    QPainter,
    QPainterPath,
    QPen,
    QRegion,
    QResizeEvent,
    QPixmap,
    QImage,
)
from PySide6.QtWidgets import (
    QGraphicsObject,
    QFrame,
    QGraphicsDropShadowEffect,
    QGraphicsScene,
    QGraphicsView,
    QVBoxLayout,
    QWidget,
    QSizePolicy,
)

from ....config import (
    PREVIEW_WINDOW_CLOSE_DELAY_MS,
    PREVIEW_WINDOW_CORNER_RADIUS,
    PREVIEW_WINDOW_DEFAULT_WIDTH,
    PREVIEW_WINDOW_MUTED,
)
from ....application.services.video_preparation_service import PreparedVideo
from ...detail_profile import profiled_render_stage
from ...detail_pipeline import DetailRenderTransaction, VideoPresentationState
from ...preview_preparation import preview_event
from ...preview_policy import immediate_feedback_enabled
from ...i18n import tr
from ..media import MediaController
from .video_area import VideoArea

try:
    from PySide6.QtMultimediaWidgets import QGraphicsVideoItem
except (ImportError, AttributeError):  # pragma: no cover - optional Qt module
    QGraphicsVideoItem = None  # type: ignore[assignment]


_PREVIEW_WINDOW_SHADOW_PADDING = 12
_RHI_PREVIEW_SHADOW_BLUR_RADIUS = 48.0
_RHI_PREVIEW_SHADOW_OFFSET_Y = 12
_RHI_PREVIEW_SHADOW_PADDING = int(
    _RHI_PREVIEW_SHADOW_BLUR_RADIUS + abs(_RHI_PREVIEW_SHADOW_OFFSET_Y)
)


class _PreviewWheelGuard(QObject):
    """Block wheel gestures inside long-press preview popups.

    Gallery long-press previews are intentionally read-only. Swallowing wheel
    events here prevents the embedded renderers from interpreting the gesture
    as zoom input while the preview is visible.
    """

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:  # type: ignore[override]
        del watched
        if event.type() == QEvent.Type.Wheel:
            event.accept()
            return True
        return False


class _RoundedVideoItem(QGraphicsVideoItem or QGraphicsObject):
    """Graphics video item that clips playback to a rounded rectangle."""

    framePainted = Signal()

    def __init__(self, corner_radius: int) -> None:
        if QGraphicsVideoItem is None:  # pragma: no cover - optional Qt module
            raise RuntimeError(
                "PySide6.QtMultimediaWidgets is unavailable; install PySide6 with "
                "QtMultimediaWidgets support to enable video previews."
            )
        super().__init__()
        self._corner_radius = float(max(0, corner_radius))
        self.setAspectRatioMode(Qt.AspectRatioMode.KeepAspectRatioByExpanding)

    def set_corner_radius(self, corner_radius: int) -> None:
        radius = float(max(0, corner_radius))
        if self._corner_radius == radius:
            return
        self._corner_radius = radius
        self.update()

    def paint(self, painter: QPainter, option, widget=None) -> None:  # type: ignore[override]
        if self._corner_radius > 0.0:
            rect = self.boundingRect()
            radius = min(self._corner_radius, min(rect.width(), rect.height()) / 2.0)
            path = QPainterPath()
            path.addRoundedRect(rect, radius, radius)
            painter.setClipPath(path)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
        super().paint(painter, option, widget)
        if self.videoSink().videoFrame().isValid():
            self.framePainted.emit()


class _VideoView(QGraphicsView):
    """Hosts the rounded video item within a scene."""

    def __init__(
        self,
        on_resize: Callable[[], None],
        corner_radius: int,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self._on_resize = on_resize
        self._scene = QGraphicsScene(self)
        self._video_item = _RoundedVideoItem(corner_radius)
        self._scene.addItem(self._video_item)
        self.setScene(self._scene)
        self.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        self.viewport().setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setStyleSheet("background: transparent; border: none;")
        self._wheel_guard = _PreviewWheelGuard(self)
        self.installEventFilter(self._wheel_guard)
        self.viewport().installEventFilter(self._wheel_guard)

    def video_item(self) -> _RoundedVideoItem:
        return self._video_item

    def resizeEvent(self, event: QResizeEvent) -> None:  # type: ignore[override]
        super().resizeEvent(event)
        self._update_video_geometry()
        self._on_resize()

    def _update_video_geometry(self) -> None:
        viewport_size = self.viewport().size()
        rect = QRectF(
            0.0,
            0.0,
            float(max(0, viewport_size.width())),
            float(max(0, viewport_size.height())),
        )
        self._scene.setSceneRect(rect)
        self._video_item.setSize(rect.size())
        center = rect.center()
        self._video_item.setPos(center - self._video_item.boundingRect().center())


class _PreviewFrame(QWidget):
    """Draws rounded chrome around the embedded video widget."""

    def __init__(self, corner_radius: int, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self._corner_radius = max(0, corner_radius)
        self._border_width = 0
        self._background = QColor(18, 18, 22)
        self._border = QColor(255, 255, 255, 28)

        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAutoFillBackground(False)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)

        self._video_view = _VideoView(self._update_masks, corner_radius, self)
        layout.addWidget(self._video_view)

        self._update_masks()

    def video_item(self) -> _RoundedVideoItem:
        return self._video_view.video_item()

    def video_view(self) -> _VideoView:
        return self._video_view

    def set_corner_radius(self, corner_radius: int) -> None:
        radius = max(0, corner_radius)
        if radius == self._corner_radius:
            return
        self._corner_radius = radius
        self._update_masks()
        self.update()

    def paintEvent(self, event) -> None:  # type: ignore[override]
        del event
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)

        rect = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        radius = float(self._corner_radius)
        path = QPainterPath()
        path.addRoundedRect(rect, radius, radius)

        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(self._background)
        painter.drawPath(path)

        if self._border_width > 0 and self._border.alpha() > 0:
            pen = QPen(self._border)
            pen.setWidth(self._border_width)
            painter.setPen(pen)
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawPath(path)

    def resizeEvent(self, event: QResizeEvent) -> None:  # type: ignore[override]
        super().resizeEvent(event)
        self._update_masks()

    def _update_masks(self) -> None:
        video_radius = max(0, self._corner_radius)
        self._video_view.video_item().set_corner_radius(video_radius)
        self.update()


class _RhiShadowFrame(QWidget):
    """Paints the rounded backing shape that receives the popup shadow."""

    def __init__(self, corner_radius: int, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self._corner_radius = max(0, corner_radius)
        self._background = QColor(18, 18, 22)
        self._paint_count = 0
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_NoSystemBackground, True)
        self.setAutoFillBackground(False)

    def set_corner_radius(self, corner_radius: int) -> None:
        radius = max(0, corner_radius)
        if radius == self._corner_radius:
            return
        self._corner_radius = radius
        self.update()

    def paintEvent(self, event) -> None:  # type: ignore[override]
        del event
        self._paint_count += 1
        if not getattr(self, "_paint_background", True):
            return
        if self.width() <= 0 or self.height() <= 0:
            return

        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        rect = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        radius = max(
            0.0,
            min(float(self._corner_radius), min(rect.width(), rect.height()) / 2.0),
        )

        path = QPainterPath()
        path.addRoundedRect(rect, radius, radius)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(self._background)
        painter.drawPath(path)


def _bottom_rounded_region(size: QSize, corner_radius: int) -> QRegion:
    """Return a hard child clip that only protects the bottom popup corners."""

    width = max(1, int(size.width()))
    height = max(1, int(size.height()))
    radius = max(0.0, min(float(corner_radius), width / 2.0, height / 2.0))
    if radius <= 0.0:
        return QRegion(0, 0, width, height)

    path = QPainterPath()
    path.moveTo(0.0, 0.0)
    path.lineTo(float(width), 0.0)
    path.lineTo(float(width), float(height) - radius)
    path.quadTo(float(width), float(height), float(width) - radius, float(height))
    path.lineTo(radius, float(height))
    path.quadTo(0.0, float(height), 0.0, float(height) - radius)
    path.closeSubpath()
    return QRegion(path.toFillPolygon().toPolygon())


class _StaticPreviewShadow:
    """Rasterize the existing Qt blur once per geometry/style/DPR revision."""

    def __init__(self, owner: QWidget) -> None:
        self.scene = QGraphicsScene(owner)
        self.key = None
        self.pixmap: QPixmap | None = None
        self.generations = 0

    def get(self, content: QSize, padding: int, radius: int, dpr: float) -> QPixmap:
        key = (
            content.width(),
            content.height(),
            padding,
            radius,
            dpr,
            (0, 0, 0, 120),
            48.0,
            12,
            (18, 18, 22),
        )
        if key == self.key and self.pixmap is not None:
            return self.pixmap
        self.scene.clear()
        shape = QPainterPath()
        shape.addRoundedRect(
            QRectF(padding, padding, content.width(), content.height()), radius, radius
        )
        item = self.scene.addPath(shape, QPen(Qt.PenStyle.NoPen), QColor(18, 18, 22))
        effect = QGraphicsDropShadowEffect()
        effect.setBlurRadius(48.0)
        effect.setOffset(0, 12)
        effect.setColor(QColor(0, 0, 0, 120))
        item.setGraphicsEffect(effect)
        size = QSize(content.width() + 2 * padding, content.height() + 2 * padding)
        image = QImage(size * dpr, QImage.Format.Format_ARGB32_Premultiplied)
        image.setDevicePixelRatio(dpr)
        image.fill(Qt.GlobalColor.transparent)
        painter = QPainter(image)
        self.scene.render(
            painter,
            QRectF(0, 0, size.width(), size.height()),
            QRectF(0, 0, size.width(), size.height()),
        )
        painter.end()
        self.pixmap = QPixmap.fromImage(image)
        self.key = key
        self.generations += 1
        return self.pixmap


class _RhiPreviewPopup(QWidget):
    """Transparent popup wrapper hosting an RHI video area and shadow backplate."""

    displaySizeChanged = Signal(QSizeF)
    _PROFILE_RAW = "raw"
    _PROFILE_EDITED = "edited"

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self._profile_scope = "long_press_preview"
        self._profile_request_generation = 0
        self._corner_radius = PREVIEW_WINDOW_CORNER_RADIUS
        self._shadow_padding = _RHI_PREVIEW_SHADOW_PADDING
        default_height = max(1, int(PREVIEW_WINDOW_DEFAULT_WIDTH * 9 / 16))
        self._content_size = QSize(PREVIEW_WINDOW_DEFAULT_WIDTH, default_height)
        flags = (
            Qt.WindowType.Tool
            | Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.NoDropShadowWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.WindowDoesNotAcceptFocus
        )
        self.setWindowFlags(flags)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_NoSystemBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        self.setAutoFillBackground(False)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)

        self._shadow_frame = _RhiShadowFrame(self._corner_radius, self)
        self._shadow_cache = _StaticPreviewShadow(self)

        self._content_frame = _RhiShadowFrame(self._corner_radius, self)

        self._wheel_guard = _PreviewWheelGuard(self)
        for target in (self, self._shadow_frame, self._content_frame):
            target.installEventFilter(self._wheel_guard)
        self._active_render_profile: str | None = None
        self._prepared_render_profile: str | None = None
        self._video_area = self._create_video_area()
        self._set_rounding_mode()
        self.resize_preview(self._content_size)
        self.hide()

    def resize_preview(self, size: QSize) -> None:
        content_width = max(1, int(size.width()))
        content_height = max(1, int(size.height()))
        self._content_size = QSize(content_width, content_height)
        total_size = QSize(
            content_width + 2 * self._shadow_padding,
            content_height + 2 * self._shadow_padding,
        )
        if self.size() != total_size:
            self.resize(total_size)
        self._layout_layers()

    def show_preview(
        self,
        source: Path,
        *,
        adjustments: Mapping[str, object] | None,
        trim_range_ms: tuple[int, int] | None,
        adjusted_preview: bool,
        presentation_state: VideoPresentationState | None = None,
    ) -> None:
        self.prepare_media(
            source, adjustments=adjustments, trim_range_ms=trim_range_ms,
            adjusted_preview=adjusted_preview, presentation_state=presentation_state,
            speculative=False,
        )
        self.activate_preview()
        self._video_area.activate_preview_playback()

    def prepare_media(
        self, source: Path, *, adjustments, trim_range_ms, adjusted_preview,
        presentation_state: VideoPresentationState | None = None, speculative: bool = True,
    ) -> None:
        if presentation_state is not None:
            self._profile_request_generation = presentation_state.generation
        self._video_area.complete_runtime()
        self._video_area.set_muted(PREVIEW_WINDOW_MUTED)
        self._video_area.set_viewport_fill_enabled(True)
        self._video_area.edit_viewer.set_crop_framing_enabled(True)
        render_profile = self._render_profile(
            adjustments=adjustments,
            trim_range_ms=trim_range_ms,
            adjusted_preview=adjusted_preview,
        )
        rebuilt = self._prepare_video_area_for_profile(render_profile)
        if not rebuilt and self._video_area.has_video():
            self._video_area.stop()
        self._set_rounding_mode()
        # macOS/Metal can fail when the same long-press popup alternates
        # between two QRhiWidget-backed child surfaces. Keep every mac preview
        # on the GL/adjusted surface; unedited videos still pass empty
        # adjustments and no trim.
        internal_adjusted_preview = bool(adjusted_preview or sys.platform == "darwin")
        prepared_options = {}
        if presentation_state is not None:
            prepared_options["presentation_state"] = replace(
                presentation_state,
                adjusted_preview=internal_adjusted_preview,
            )
        self._video_area.present_video(
            source,
            adjustments=adjustments,
            trim_range_ms=trim_range_ms,
            adjusted_preview=internal_adjusted_preview,
            **prepared_options,
        )
        # Loading/seek is asynchronous even for an already confirmed request.
        self._video_area.prepare_preview_frame()

    @profiled_render_stage("native_popup_show")
    def activate_preview(self) -> None:
        self._active_render_profile = self._prepared_render_profile
        self.show()
        self.raise_()

    def close_preview(self) -> None:
        if getattr(self._video_area, "_runtime_ready", True) and self._video_area.has_video():
            self._video_area.stop()
        self.hide()

    def resizeEvent(self, event: QResizeEvent) -> None:  # type: ignore[override]
        super().resizeEvent(event)
        self._layout_layers()

    def paintEvent(self, event) -> None:
        del event
        before = self._shadow_cache.generations
        shadow = self._shadow_cache.get(
            self._content_size, self._shadow_padding, self._corner_radius, self.devicePixelRatioF()
        )
        if before != self._shadow_cache.generations:
            preview_event("shadow_generated", self._video_area._detail_request_generation)
        painter = QPainter(self)
        painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_Clear)
        painter.fillRect(self.rect(), Qt.GlobalColor.transparent)
        painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_SourceOver)
        feedback = getattr(self, "_feedback_owner", None)
        if feedback is not None and feedback._feedback_started and not feedback._presented:
            feedback._paint_feedback_shadow(painter, self, shadow)
        else:
            painter.drawPixmap(0, 0, shadow)

    @classmethod
    def _render_profile(
        cls,
        *,
        adjustments: Mapping[str, object] | None,
        trim_range_ms: tuple[int, int] | None,
        adjusted_preview: bool,
    ) -> str:
        if adjusted_preview or trim_range_ms is not None or bool(adjustments):
            return cls._PROFILE_EDITED
        return cls._PROFILE_RAW

    def _prepare_video_area_for_profile(self, profile: str) -> bool:
        previous_profile = getattr(self, "_active_render_profile", None)
        should_rebuild = (
            sys.platform == "darwin"
            and previous_profile is not None
            and previous_profile != profile
        )
        if should_rebuild:
            raise RuntimeError("Preview profile transition requires a fresh native popup shell")
        # A speculative source has no native rendering profile until its surface
        # is activated. Rebinding an unexposed shell does not switch Metal
        # surfaces and avoids constructing/deleting QRhi trees on ordinary clicks.
        self._prepared_render_profile = profile
        return should_rebuild

    def _create_video_area(self) -> VideoArea:
        video_area = VideoArea(self._content_frame, staged=True, profile_scope="long_press_preview")
        video_area.set_controls_enabled(False)
        video_area.hide_controls(animate=False)
        video_area.set_surface_color("#121216")
        video_area.displaySizeChanged.connect(self.displaySizeChanged.emit)
        for target in (
            video_area,
            video_area._surface_stack,
            video_area._renderer,
            video_area._edit_viewer,
        ):
            target.installEventFilter(self._wheel_guard)
        return video_area

    def _layout_layers(self) -> None:
        layout_key = (self.width(), self.height(), self._corner_radius, id(self._video_area))
        if getattr(self, "_layout_key", None) == layout_key:
            return
        self._layout_key = layout_key
        content_rect = QRect(
            self._shadow_padding,
            self._shadow_padding,
            max(1, self.width() - 2 * self._shadow_padding),
            max(1, self.height() - 2 * self._shadow_padding),
        )
        self._shadow_frame.setGeometry(content_rect)
        self._content_frame.setGeometry(content_rect)
        self._content_frame.setMask(
            _bottom_rounded_region(content_rect.size(), self._corner_radius)
        )
        self._video_area.setGeometry(QRect(0, 0, content_rect.width(), content_rect.height()))
        self._content_frame.raise_()
        self._video_area.raise_()
        cover = getattr(self, "_cover", None)
        if cover is not None:
            cover.setGeometry(self._video_area.geometry())
            cover.raise_()

    def _set_rounding_mode(self) -> None:
        rounding_key = (id(self._video_area), self._corner_radius)
        if getattr(self, "_rounding_key", None) == rounding_key:
            return
        self._rounding_key = rounding_key
        self._shadow_frame.set_corner_radius(self._corner_radius)
        self._content_frame.set_corner_radius(self._corner_radius)
        self._video_area.set_transparent_preview_enabled(
            True,
            corner_radius=float(self._corner_radius),
        )


class _PreviewPlaceholder(QWidget):
    """Paint an existing thumbnail without another image loader or source decoder."""

    painted = Signal()

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.pixmap: QPixmap | None = None

    def paintEvent(self, event) -> None:
        del event
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        path = QPainterPath()
        path.addRoundedRect(
            QRectF(self.rect()), PREVIEW_WINDOW_CORNER_RADIUS, PREVIEW_WINDOW_CORNER_RADIUS
        )
        painter.setClipPath(path)
        painter.fillRect(self.rect(), QColor(18, 18, 22))
        pixmap = self.pixmap
        if pixmap is not None and not pixmap.isNull():
            if sys.platform == "win32":
                # Scale a centered crop directly into the backing store. A
                # full-size temporary pixmap is costly on every high-DPI paint.
                target = QRectF(self.rect())
                source = QRectF(pixmap.rect())
                crop_size = target.size().scaled(source.size(), Qt.AspectRatioMode.KeepAspectRatio)
                crop = QRectF(source.topLeft(), crop_size)
                crop.moveCenter(source.center())
                painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
                painter.drawPixmap(target, pixmap, crop)
            else:
                scaled = pixmap.scaled(
                    self.size() * self.devicePixelRatioF(),
                    Qt.AspectRatioMode.KeepAspectRatioByExpanding,
                    Qt.TransformationMode.SmoothTransformation,
                )
                scaled.setDevicePixelRatio(self.devicePixelRatioF())
                size = scaled.deviceIndependentSize()
                painter.drawPixmap(
                    QPoint(
                        int((self.width() - size.width()) / 2),
                        int((self.height() - size.height()) / 2),
                    ),
                    scaled,
                )

        painter.end()
        self.painted.emit()


class PreviewWindow(QWidget):
    """Independent, reusable GPU-first preview with lazy raster compatibility."""

    previewClosed = Signal(int)
    mediaPresented = Signal(int)
    previewUnavailable = Signal(str)
    playbackUnavailable = Signal(int)

    def __init__(
        self, parent: Optional[QWidget] = None, *, preparation_service_getter=None
    ) -> None:
        flags = (
            Qt.WindowType.Tool
            | Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.WindowDoesNotAcceptFocus
            | Qt.WindowType.NoDropShadowWindowHint
        )
        super().__init__(parent, flags)
        self._profile_scope = "long_press_preview"
        self._preparation_service_getter = preparation_service_getter
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self._feedback_enabled = immediate_feedback_enabled()
        self._feedback_started = False
        self._feedback_painted = False
        self._feedback_host = None
        self._animation = None
        self._animation_epoch = 0
        self._animation_progress = 1.0
        self._animation_complete = True
        self._gpu_started_generation = None
        self._gpu_ready_generation = None
        self._shadow_padding = (_RHI_PREVIEW_SHADOW_PADDING if self._feedback_enabled
                                else _PREVIEW_WINDOW_SHADOW_PADDING)
        self._corner_radius = PREVIEW_WINDOW_CORNER_RADIUS
        self._content_size = QSize(
            PREVIEW_WINDOW_DEFAULT_WIDTH, int(PREVIEW_WINDOW_DEFAULT_WIDTH * 9 / 16)
        )
        self._current_native_size = QSizeF()
        self._anchor_rect = None
        self._anchor_point = None
        self._aspect_ratio_hint = None
        self._using_rhi_popup = False
        self._rhi_popup = None
        self._media = None
        self._raster_frame_handler = None
        self._raster_error_handler = None
        self._raster_play_pending = False
        self._frame = None
        self._placeholder = _PreviewPlaceholder(self)
        self._placeholder.painted.connect(self._placeholder_painted)
        self._shadow_pixmap = None
        self._shadow_key = None
        self._shadow_cache = _StaticPreviewShadow(self)
        self._request_generation = 0
        self._closing_generation = None
        self._prepared: PreparedVideo | None = None
        self._transaction = None
        self._gpu_failed = False
        self._fallback_attempted = False
        self._presented = False
        self._activated = False
        self._preparation_unavailable = False
        self._requires_gpu_reveal_barrier = sys.platform == "win32"
        self._gpu_reveal_epoch = 0
        self._gpu_reveal_pending = False
        self._gpu_reveal_armed = False
        self._gpu_reveal_submission: tuple[int, QWidget, int] | None = None
        self._gpu_reveal_min_serial = 0
        self._unavailable_reported = False
        self._wheel_guard = _PreviewWheelGuard(self)
        self.installEventFilter(self._wheel_guard)
        self._placeholder.installEventFilter(self._wheel_guard)
        self._close_timer = QTimer(self)
        self._close_timer.setSingleShot(True)
        self._close_timer.timeout.connect(self._close_current_generation)
        self._first_frame_timer = QTimer(self)
        self._first_frame_timer.setSingleShot(True)
        self._first_frame_timer.setInterval(5000)
        self._first_frame_timer.timeout.connect(self._first_frame_timeout)
        self._apply_content_size(self._content_size.width(), self._content_size.height())
        self.hide()

    def show_placeholder(
        self, pixmap, at=None, *, request_generation: int, defer_show: bool = False
    ) -> None:
        self._close_timer.stop()
        self._stop_animation()
        self._feedback_started = self._feedback_painted = False
        self._feedback_host = None
        self._animation_complete = True
        self._gpu_started_generation = None
        self._invalidate_gpu_reveal()
        if self._requires_gpu_reveal_barrier and self._rhi_popup is not None:
            self._rhi_popup.setWindowOpacity(0.0)
        self._closing_generation = None
        self._request_generation = int(request_generation)
        self._prepared = self._transaction = None
        self._fallback_attempted = self._presented = self._unavailable_reported = False
        self._raster_play_pending = False
        self._activated = not defer_show
        self._preparation_unavailable = False
        self._current_native_size = QSizeF()
        self._anchor_rect = at if isinstance(at, QRect) else None
        self._anchor_point = at if isinstance(at, QPoint) else None
        self._placeholder.pixmap = pixmap
        if isinstance(pixmap, QPixmap) and not pixmap.isNull():
            self._current_native_size = QSizeF(pixmap.deviceIndependentSize())
        if self._frame is not None:
            self._frame.hide()
        self._placeholder.show()
        self._using_rhi_popup = False
        self._apply_layout_for_anchor()
        if not defer_show:
            self.show()
            self.raise_()
        self._placeholder.update()
        if self._activated:
            self._first_frame_timer.start()
        if not defer_show:
            preview_event("popup_visible", self._request_generation)

    def show_prepared(self, prepared: PreparedVideo, transaction: DetailRenderTransaction) -> None:
        if transaction.generation != self._request_generation or self._closing_generation is not None:
            return
        self._activated = True
        self._first_frame_timer.start()
        self.prepare_preview(prepared, transaction, speculative=False)

    def update_thumbnail(self, pixmap: QPixmap, generation: int) -> None:
        if generation != self._request_generation or self._closing_generation is not None:
            return
        self._placeholder.pixmap = pixmap
        self._placeholder.update()
        if self._rhi_popup is not None:
            self._rhi_popup._cover.pixmap = pixmap
            self._rhi_popup._cover.update()

    def activate_preview(self, generation: int) -> None:
        if generation != self._request_generation or self._closing_generation is not None:
            return
        self._activated = True
        self._first_frame_timer.start()
        if self._feedback_enabled:
            self._start_feedback()
        if self._preparation_unavailable:
            self.show_unavailable()
        elif self._using_rhi_popup and self._rhi_popup is not None:
            self._maybe_start_gpu()
        elif self._prepared is not None:
            self._fallback()

    def prepare_preview(
        self, prepared: PreparedVideo, transaction: DetailRenderTransaction,
        *, speculative: bool = True,
    ) -> None:
        if (
            transaction.generation != self._request_generation
            or self._closing_generation is not None
        ):
            return
        self._prepared, self._transaction = prepared, transaction
        if (
            prepared.metadata.rotation_cw is None
            or prepared.metadata.raw_width <= 0
            or prepared.metadata.raw_height <= 0
        ):
            self.show_unavailable()
            return
        width, height = prepared.metadata.display_size
        rotate = int(float(prepared.adjustments.get("Crop_Rotate90", 0))) % 4
        if rotate % 2:
            width, height = height, width
        self._current_native_size = QSizeF(width, height)
        self._apply_layout_for_anchor()
        if os.environ.get("IPHOTO_PREVIEW_BACKEND", "auto").lower() == "raster" or self._gpu_failed:
            if self._activated:
                self._fallback()
            return
        try:
            self._ensure_rhi_popup(prepared)
            self._using_rhi_popup = True
            self._apply_layout_for_anchor()
            metadata = prepared.metadata
            state = VideoPresentationState(
                transaction.generation,
                prepared.render_adjustments(),
                prepared.trim_range_ms,
                prepared.adjusted_preview,
                metadata.rotation_cw,
                metadata.raw_width,
                metadata.raw_height,
                metadata.linux_180_hint,
                transaction,
            )
            self._rhi_popup._video_area._profile_request_generation = transaction.generation
            for surface in (self._rhi_popup._video_area.renderer, self._rhi_popup._video_area.edit_viewer):
                surface._profile_request_generation = transaction.generation
            preview_event("media_prepare_start", transaction.generation)
            self._rhi_popup.prepare_media(
                prepared.media_path,
                adjustments=prepared.adjustments,
                trim_range_ms=prepared.trim_range_ms,
                adjusted_preview=prepared.adjusted_preview,
                presentation_state=state,
                speculative=speculative or self._feedback_started,
            )
            if self._activated:
                self._maybe_start_gpu()
            if self._activated and not self._requires_gpu_reveal_barrier:
                preview_event("popup_visible", transaction.generation)
            preview_event("source_set", transaction.generation, backend="gpu")
        except Exception:  # noqa: BLE001 - optional GPU initialization boundary
            logging.getLogger(__name__).exception("GPU long-press preview initialization failed")
            self._gpu_failure()

    def _animation_is_current(self, generation: int, epoch: int) -> bool:
        return (generation == self._request_generation and epoch == self._animation_epoch
                and self._closing_generation is None and self._activated)

    def _stop_animation(self) -> None:
        self._animation_epoch += 1
        animation, self._animation = self._animation, None
        if animation is not None:
            animation.stop()
            animation.deleteLater()

    def _start_feedback(self) -> None:
        if self._feedback_started:
            return
        self._feedback_started = True
        self._animation_complete = False
        self._animation_progress = 0.0
        if (sys.platform == "darwin" and not self._gpu_failed
                and os.environ.get("IPHOTO_PREVIEW_BACKEND", "auto").lower() != "raster"):
            # This is the only native tool shown for the gesture. All QRhi
            # children already have their final parents, but remain hidden.
            if (self._prepared is None and self._rhi_popup is not None
                    and self._rhi_popup._active_render_profile is not None):
                # Unknown metadata cannot choose a previously bound profile.
                # Retire its hidden shell before showing the unbound replacement.
                previous = self._rhi_popup
                if self._frame is not None and self._frame.parentWidget() is previous._content_frame:
                    self._frame.setParent(self)
                previous.close_preview()
                previous.deleteLater()
                self._rhi_popup = None
            self._ensure_rhi_popup(None)
            popup = self._rhi_popup
            popup._feedback_owner = self
            popup._shadow_cache = self._shadow_cache
            popup._video_area.hide()
            popup._shadow_frame.hide()
            popup._content_frame._paint_background = False
            popup._cover.pixmap = self._placeholder.pixmap
            self._feedback_host = popup
        else:
            self._feedback_host = self
        self._apply_layout_for_anchor()
        self._update_feedback_geometry()
        self._show_feedback_host()
        generation, epoch = self._request_generation, self._animation_epoch
        animation = QVariantAnimation(self)
        self._animation = animation
        animation.setDuration(120)
        animation.setStartValue(0.0)
        animation.setEndValue(1.0)
        animation.setEasingCurve(QEasingCurve.Type.OutCubic)
        animation.valueChanged.connect(lambda value: self._advance_animation(value)
            if self._animation_is_current(generation, epoch) else None)
        animation.finished.connect(lambda: self._finish_animation(generation, epoch))
        preview_event("animation_start", generation)
        animation.start()

    def _show_feedback_host(self) -> None:
        host = self._feedback_host
        if host is not None:
            placeholder = host._cover if host is self._rhi_popup else self._placeholder
            placeholder.show()
            placeholder.raise_()
            if not host.isVisible():
                if host is self and sys.platform == "win32" and not self._feedback_painted:
                    # Windows can composite this tool's retained bitmap as soon
                    # as it is shown, before Qt paints the new thumbnail.
                    self.setWindowOpacity(0.0)
                host.show()
                host.raise_()

    def _advance_animation(self, value) -> None:
        self._animation_progress = float(value)
        self._update_feedback_geometry()

    def _feedback_rect(self, host) -> QRectF:
        pad = host._shadow_padding
        target = QRectF(pad, pad, self._content_size.width(), self._content_size.height())
        anchor = self._anchor_rect
        if anchor is None:
            return target
        if sys.platform == "win32":
            # A hidden Windows popup's native position can still belong to the
            # previous preview after move(). Use the new logical window origin
            # for both the thumbnail and its shadow from the first paint.
            start_pos = anchor.topLeft() - host.geometry().topLeft()
        else:
            start_pos = host.mapFromGlobal(anchor.topLeft())
        start = QRectF(start_pos, anchor.size())
        t = self._animation_progress
        return QRectF(start.x() + (target.x() - start.x()) * t,
                      start.y() + (target.y() - start.y()) * t,
                      start.width() + (target.width() - start.width()) * t,
                      start.height() + (target.height() - start.height()) * t)

    def _update_feedback_geometry(self) -> None:
        host = self._feedback_host
        if host is None:
            return
        rect = self._feedback_rect(host).toAlignedRect()
        placeholder = host._cover if host is self._rhi_popup else self._placeholder
        if host is self._rhi_popup:
            rect.translate(-host._shadow_padding, -host._shadow_padding)
        placeholder.setGeometry(rect)
        host.update()

    def _paint_feedback_shadow(self, painter, host, pixmap) -> None:
        rect = self._feedback_rect(host)
        sx = rect.width() / max(1, self._content_size.width())
        sy = rect.height() / max(1, self._content_size.height())
        pad = host._shadow_padding
        outer = rect.adjusted(-pad * sx, -pad * sy, pad * sx, pad * sy)
        painter.drawPixmap(outer, pixmap, QRectF(pixmap.rect()))

    def _placeholder_painted(self) -> None:
        if (not self._feedback_started or self._feedback_painted or not self._activated
                or self._closing_generation is not None):
            return
        generation, epoch = self._request_generation, self._animation_epoch
        needs_reveal = self._feedback_host is self and self.windowOpacity() == 0.0

        def publish() -> None:
            if self._feedback_painted or not self._animation_is_current(generation, epoch):
                return
            if needs_reveal:
                self.setWindowOpacity(1.0)
            self._feedback_painted = True
            preview_event("placeholder_visible", generation)
            self._maybe_start_gpu(after_feedback_flush=needs_reveal)

        if needs_reveal:
            # The child's paint signal precedes Qt's flush to the native window.
            QTimer.singleShot(0, self, publish)
        else:
            publish()

    def _finish_animation(self, generation: int, epoch: int) -> None:
        if not self._animation_is_current(generation, epoch):
            return
        self._animation_progress = 1.0
        self._animation_complete = True
        self._update_feedback_geometry()
        preview_event("animation_end", generation)
        if self._raster_play_pending:
            self._frame.show()
            self._show_feedback_host()
            self._start_raster_playback()
        self._maybe_start_gpu()
        if self._gpu_ready_generation == generation:
            self._gpu_presented(generation)

    def _maybe_start_gpu(self, *, after_feedback_flush: bool = False) -> None:
        popup = self._rhi_popup
        if (not self._activated or self._closing_generation is not None
                or self._prepared is None or popup is None or not self._using_rhi_popup):
            return
        if self._feedback_started:
            if not self._feedback_painted:
                return
            if not self._requires_gpu_reveal_barrier and not self._animation_complete:
                # Without the Windows opacity barrier, showing the GPU tool
                # would place its static cover over the running animation.
                return
            if (self._feedback_host is popup and
                    popup._video_area._preview_first_valid_generation != popup._video_area._media_generation):
                return
        if self._gpu_started_generation == self._request_generation:
            return
        self._gpu_started_generation = self._request_generation
        generation = self._request_generation
        def start():
            if not self._gpu_request_is_current(popup, generation):
                return
            if self._feedback_host is popup:
                popup._video_area.show()
            popup.activate_preview()
        if self._feedback_started and not after_feedback_flush:
            QTimer.singleShot(0, start)
        else:
            start()

    @profiled_render_stage("popup_prepare")
    def _ensure_rhi_popup(self, prepared: PreparedVideo | None) -> None:
        profile = None if prepared is None else _RhiPreviewPopup._render_profile(
            adjustments=prepared.adjustments,
            trim_range_ms=prepared.trim_range_ms,
            adjusted_preview=prepared.adjusted_preview,
        )
        previous = self._rhi_popup
        if (
            previous is not None
            and profile is not None
            and sys.platform == "darwin"
            and previous._active_render_profile is not None
            and previous._active_render_profile != profile
        ):
            # Rebuild an independent top-level shell, not QRhi children beneath
            # an already-native popup, and never reparent visible media widgets.
            if self._frame is not None and self._frame.parentWidget() is previous._content_frame:
                self._frame.setParent(self)
            previous.close_preview()
            previous.deleteLater()
            self._rhi_popup = None
        if self._rhi_popup is None:
            popup = _RhiPreviewPopup(self.parentWidget())
            self._rhi_popup = popup
            popup.installEventFilter(self)
            if self._feedback_enabled:
                popup._shadow_cache = self._shadow_cache
            popup._cover = _PreviewPlaceholder(popup._content_frame)
            popup._cover.painted.connect(self._popup_callback(popup, "_placeholder_painted", False))
            prepared_signal = getattr(popup._video_area, "mediaFramePrepared", None)
            if prepared_signal is not None:
                prepared_signal.connect(self._popup_callback(popup, "_frame_prepared"))
            if self._requires_gpu_reveal_barrier:
                popup._video_area.surfaceFrameSubmitted.connect(
                    self._popup_callback(popup, "_on_gpu_content_submitted"))
                popup._video_area.surfaceCompositionSubmitted.connect(
                    self._popup_callback(popup, "_on_gpu_composition_submitted"))
                popup._video_area.surfaceInvalidated.connect(
                    self._popup_callback(popup, "_on_gpu_surface_invalidated"))
            else:
                popup._video_area.mediaFirstFrameReady.connect(
                    self._popup_callback(popup, "_gpu_presented", False))
            popup._video_area.mediaLoadFailed.connect(
                self._popup_callback(popup, "_media_failed", False))
            popup.displaySizeChanged.connect(self._popup_callback(popup, "_on_native_size_changed", False))
            for surface in (popup._video_area.renderer, popup._video_area.edit_viewer):
                surface.renderFailed.connect(self._popup_callback(popup, "_queue_gpu_failure"))
        if self._requires_gpu_reveal_barrier:
            self._begin_gpu_reveal(self._rhi_popup)
        self._rhi_popup._cover.pixmap = self._placeholder.pixmap
        self._rhi_popup._cover.setGeometry(self._rhi_popup._video_area.geometry())
        self._rhi_popup._cover.update()
        if self._requires_gpu_reveal_barrier:
            # Keep the backing store free of a thumbnail under the shader's
            # antialiased edge when the native window is finally revealed.
            self._rhi_popup._cover.hide()
        else:
            self._rhi_popup._cover.show()
            self._rhi_popup._cover.raise_()

    def _popup_callback(self, popup, method_name: str, include_popup: bool = True):
        owner_ref, popup_ref = weakref.ref(self), weakref.ref(popup)
        def invoke(*args):
            owner, shell = owner_ref(), popup_ref()
            if owner is None or shell is None or shell is not owner._rhi_popup:
                return
            method = getattr(owner, method_name)
            return method(shell, *args) if include_popup else method(*args)
        return invoke

    def _frame_prepared(self, popup, generation: int) -> None:
        if popup is self._rhi_popup and generation == self._request_generation:
            self._maybe_start_gpu()

    def eventFilter(self, watched, event):
        if watched is self._rhi_popup and event.type() == QEvent.Type.PlatformSurface:
            kind = event.surfaceEventType()
            preview_event("native_surface", self._request_generation,
                          event=getattr(kind, "name", str(kind)))
        return super().eventFilter(watched, event)

    def _invalidate_gpu_reveal(self) -> None:
        self._gpu_ready_generation = None
        self._gpu_reveal_epoch += 1
        self._gpu_reveal_pending = False
        self._gpu_reveal_armed = False
        self._gpu_reveal_submission = None
        self._gpu_reveal_min_serial = 0

    def _begin_gpu_reveal(self, popup: _RhiPreviewPopup, min_serial: int = 0) -> None:
        self._invalidate_gpu_reveal()
        self._gpu_reveal_pending = True
        self._gpu_reveal_min_serial = max(0, int(min_serial))
        # A QWidget cover cannot cover an AlwaysStackOnTop QRhi surface.
        # Keep that attribute for transparent corners, and conceal the entire
        # native popup until current content has replaced its retained buffer.
        popup.setWindowOpacity(0.0)

    def _gpu_request_is_current(self, popup: _RhiPreviewPopup, generation: int) -> bool:
        return bool(
            popup is self._rhi_popup
            and generation == self._request_generation
            and self._using_rhi_popup
            and self._prepared is not None
            and self._closing_generation is None
            and self._activated
        )

    def _on_gpu_content_submitted(
        self, popup: _RhiPreviewPopup, generation: int, serial: int
    ) -> None:
        if (
            not self._gpu_reveal_pending
            or not self._gpu_request_is_current(popup, generation)
            or serial <= 0
            or serial < self._gpu_reveal_min_serial
        ):
            return
        surface = popup._video_area.video_view()
        previous = self._gpu_reveal_submission
        if previous is not None:
            if previous[1] is surface:
                return  # Continuous frames must not move the barrier forward.
            self._begin_gpu_reveal(popup, self._gpu_reveal_min_serial)
        self._gpu_reveal_submission = (generation, surface, serial)
        epoch = self._gpu_reveal_epoch
        # The generic composition signal for this content submission is still
        # on the stack. Only a later event-loop turn may arm the next one.
        QTimer.singleShot(0, lambda: self._arm_gpu_reveal(popup, epoch))

    def _arm_gpu_reveal(self, popup: _RhiPreviewPopup, epoch: int) -> None:
        submission = self._gpu_reveal_submission
        if (
            epoch != self._gpu_reveal_epoch
            or not self._gpu_reveal_pending
            or submission is None
            or not self._gpu_request_is_current(popup, submission[0])
            or popup._video_area.video_view() is not submission[1]
        ):
            return
        self._gpu_reveal_armed = True
        popup._video_area.request_active_surface_update()

    def _on_gpu_composition_submitted(self, popup: _RhiPreviewPopup) -> None:
        submission = self._gpu_reveal_submission
        if (
            not self._gpu_reveal_armed
            or submission is None
            or not self._gpu_request_is_current(popup, submission[0])
            or popup._video_area.video_view() is not submission[1]
        ):
            return
        self._gpu_presented(submission[0])

    def _on_gpu_surface_invalidated(
        self, popup: _RhiPreviewPopup, generation: int, serial: int
    ) -> None:
        if not self._gpu_request_is_current(popup, generation):
            return
        self._begin_gpu_reveal(popup, serial)
        if self._feedback_started:
            self._show_feedback_host()
            self._update_feedback_geometry()
        self._first_frame_timer.start()

    def _gpu_presented(self, generation: int) -> None:
        if (
            generation != self._request_generation
            or not self._using_rhi_popup
            or self._prepared is None
            or self._closing_generation is not None
            or not self._activated
        ):
            return
        if self._requires_gpu_reveal_barrier:
            if not self._gpu_reveal_pending or not self._gpu_reveal_armed:
                return
        elif self._presented:
            return
        if self._gpu_ready_generation != generation:
            preview_event("gpu_reveal_barrier_passed", generation)
            self._gpu_ready_generation = generation
        if self._feedback_started and not self._animation_complete:
            return
        first_presentation = not self._presented
        self._invalidate_gpu_reveal()
        self._presented = True
        self._first_frame_timer.stop()
        self._rhi_popup._cover.hide()
        if self._feedback_host is self._rhi_popup:
            self._rhi_popup._content_frame._paint_background = True
            self._rhi_popup.update()
        if self._requires_gpu_reveal_barrier:
            self._rhi_popup.setWindowOpacity(1.0)
        self.hide()
        if first_presentation:
            if self._requires_gpu_reveal_barrier:
                preview_event("popup_visible", generation)
            preview_event("gpu_presented", generation)
            preview_event("video_visible", generation)
            self._rhi_popup._video_area.activate_preview_playback()
            self.mediaPresented.emit(generation)

    def _queue_gpu_failure(self, popup: _RhiPreviewPopup) -> None:
        generation = self._request_generation
        QTimer.singleShot(
            0,
            lambda: self._gpu_failure()
            if self._gpu_request_is_current(popup, generation) else None,
        )

    def _gpu_failure(self) -> None:
        if self._prepared is None or self._closing_generation is not None or self._gpu_failed:
            return
        self._gpu_failed = True
        popup = self._rhi_popup
        keep_host = popup is not None and popup is self._feedback_host
        if not keep_host:
            self._rhi_popup = None
        if popup is not None:
            if self._requires_gpu_reveal_barrier:
                popup.setWindowOpacity(0.0)
            if keep_host:
                if getattr(popup._video_area, "_runtime_ready", False) and popup._video_area.has_video():
                    popup._video_area.stop()
                popup._video_area.hide()
            else:
                popup.close_preview()
                popup.deleteLater()
        self._fallback()

    def _media_failed(self, _path, _message) -> None:
        if (self._prepared is not None and _path == self._prepared.media_path
                and self._closing_generation is None):
            self.show_unavailable()

    def _first_frame_timeout(self) -> None:
        if not self._presented or self._gpu_reveal_pending:
            preview_event("first_frame_timeout", self._request_generation)
            self.show_unavailable()

    def _fallback(self) -> None:
        prepared = self._prepared
        self._invalidate_gpu_reveal()
        self._using_rhi_popup = False
        if self._rhi_popup is not None:
            if self._requires_gpu_reveal_barrier:
                self._rhi_popup.setWindowOpacity(0.0)
            if self._rhi_popup is self._feedback_host:
                if self._rhi_popup._video_area.has_video():
                    self._rhi_popup._video_area.stop()
                self._rhi_popup._video_area.hide()
            else:
                self._rhi_popup.close_preview()
        if not self._activated:
            return
        if self._fallback_attempted or prepared is None or not prepared.raster_safe:
            preview_event("raster_unavailable", self._request_generation,
                          reason="already_attempted" if self._fallback_attempted else "presentation_not_supported")
            self.show_unavailable()
            return
        self._fallback_attempted = True
        try:
            if self._media is None:
                self._frame = _PreviewFrame(self._corner_radius, self)
                self._media = MediaController(self)
                self._media.set_muted(PREVIEW_WINDOW_MUTED)
            if self._raster_error_handler is not None:
                self._media.errorOccurred.disconnect(self._raster_error_handler)
                self._frame.video_item().framePainted.disconnect(self._raster_frame_handler)
            generation = self._request_generation
            self._raster_error_handler = lambda message: self._raster_failed(message, generation)
            self._raster_frame_handler = lambda: self._raster_presented(generation)
            self._media.errorOccurred.connect(self._raster_error_handler)
            self._frame.video_item().framePainted.connect(self._raster_frame_handler)
            host = self._feedback_host
            raster_parent = host._content_frame if host is not None and host is self._rhi_popup else self
            if self._frame.parentWidget() is not raster_parent:
                self._frame.setParent(raster_parent)
            self._media.set_video_output(self._frame.video_item())
            self._apply_layout_for_anchor()
            if not self._feedback_started or self._animation_complete:
                self._frame.show()
            else:
                self._frame.hide()
            if host is not None:
                self._show_feedback_host()
            else:
                self._placeholder.raise_()
                self.show()
                self.raise_()
            self._raster_play_pending = True
            self._media.load(prepared.media_path, allow_memory_cache=False)
            preview_event("source_set", self._request_generation, backend="raster")
            self._start_raster_playback()
        except Exception:  # noqa: BLE001 - compatibility backend is optional
            logging.getLogger(__name__).exception("Raster long-press preview initialization failed")
            self.show_unavailable()

    def _start_raster_playback(self) -> None:
        if self._animation_complete and self._raster_play_pending:
            self._raster_play_pending = False
            self._media.play()

    def _raster_failed(self, _message, generation=None) -> None:
        if (generation is None or generation == self._request_generation) and self._closing_generation is None:
            self.show_unavailable()

    def _raster_presented(self, generation=None) -> None:
        if (self._presented or self._using_rhi_popup or self._prepared is None
                or self._closing_generation is not None
                or (generation is not None and generation != self._request_generation)):
            return
        self._presented = True
        self._first_frame_timer.stop()
        self._placeholder.hide()
        if self._feedback_host is self._rhi_popup and self._rhi_popup is not None:
            self._rhi_popup._cover.hide()
        preview_event("video_visible", self._request_generation, backend="raster")
        preview_event("raster_presented", self._request_generation)
        self.mediaPresented.emit(self._request_generation)

    def show_unavailable(self) -> None:
        if self._closing_generation is not None:
            return
        self._first_frame_timer.stop()
        self._stop_media()
        self._using_rhi_popup = False
        self._preparation_unavailable = True
        if not self._activated:
            return
        if self._frame is not None:
            self._frame.hide()
        self._placeholder.show()
        self._placeholder.raise_()
        self._apply_layout_for_anchor()
        if self._feedback_host is not None:
            self._show_feedback_host()
        else:
            self.show()
        if not self._unavailable_reported:
            self._unavailable_reported = True
            self.previewUnavailable.emit(tr("PreviewWindow", "Video preview is unavailable."))
            self.playbackUnavailable.emit(self._request_generation)

    def show_preview(
        self,
        source: Path | str,
        at=None,
        *,
        aspect_ratio_hint=None,
        adjustments=None,
        trim_range_ms=None,
        adjusted_preview=False,
        prepared: PreparedVideo | None = None,
    ) -> None:
        """Compatibility entry point; source I/O still runs in the preparation service."""
        from ....application.services.video_preparation_service import VideoPreparationRequest
        from ...preview_preparation import PreviewPreparationScheduler, PreviewToken

        if getattr(self, "_legacy_scheduler", None) is None:
            self._legacy_scheduler = PreviewPreparationScheduler(self)
            self._legacy_scheduler.ready.connect(self._legacy_prepared)
            self._legacy_scheduler.failed.connect(self._legacy_failed)
        # Normal desktop callers use PreviewController and pass a prepared snapshot.
        service = self._preparation_service_getter() if self._preparation_service_getter else None
        self.show_placeholder(
            None, at, request_generation=self._request_generation + 1, defer_show=True
        )
        if prepared is None:
            if service is None:
                self.show_unavailable()
                return
            token = PreviewToken(0, self._request_generation, str(source))
            self._legacy_scheduler.request(
                token,
                VideoPreparationRequest(
                    str(source),
                    Path(source),
                    Path(source),
                    adjustments=adjustments or {},
                    trim_range_ms=trim_range_ms,
                    adjusted_preview=adjusted_preview,
                    use_persisted_edits=adjustments is None and trim_range_ms is None,
                ),
                service,
            )
        else:
            self._legacy_prepared(None, prepared)

    def _legacy_prepared(self, token, prepared) -> None:
        if token is not None and token.request_generation != self._request_generation:
            return
        from ...detail_pipeline import AssetSourceIdentity

        self.show_prepared(
            prepared,
            DetailRenderTransaction(
                generation=self._request_generation,
                asset_id=prepared.asset_id,
                media_kind="video",
                source_identity=AssetSourceIdentity.create(
                    prepared.media_path,
                    size_bytes=prepared.size_bytes,
                    source_mtime_ns=prepared.mtime_ns,
                ),
            ),
        )

    def _legacy_failed(self, token, error) -> None:
        if (
            token.request_generation == self._request_generation
            and self._closing_generation is None
        ):
            self.show_unavailable()

    def close_preview(self, delayed: bool = True) -> None:
        self._stop_animation()
        self._closing_generation = self._request_generation
        self._invalidate_gpu_reveal()
        self._first_frame_timer.stop()
        scheduler = getattr(self, "_legacy_scheduler", None)
        if scheduler is not None:
            scheduler.cancel()
        if delayed:
            self._close_timer.start(PREVIEW_WINDOW_CLOSE_DELAY_MS)
        else:
            self._do_close()

    def _close_current_generation(self) -> None:
        if self._closing_generation == self._request_generation:
            self._do_close()

    def _stop_media(self) -> None:
        self._invalidate_gpu_reveal()
        self._using_rhi_popup = False
        self._raster_play_pending = False
        if self._media is not None:
            self._media.unload(release_video_output=True)
        if self._rhi_popup is not None:
            if self._requires_gpu_reveal_barrier:
                self._rhi_popup.setWindowOpacity(0.0)
            if self._rhi_popup is self._feedback_host:
                if self._rhi_popup._video_area.has_video():
                    self._rhi_popup._video_area.stop()
                self._rhi_popup._video_area.hide()
            else:
                self._rhi_popup.close_preview()

    def _do_close(self) -> None:
        self._close_timer.stop()
        self._first_frame_timer.stop()
        self._stop_media()
        if self._feedback_host is not None:
            self._feedback_host.hide()
        self._stop_animation()
        self.hide()
        if sys.platform == "win32" and self.windowOpacity() == 0.0:
            self.setWindowOpacity(1.0)
        generation = self._request_generation
        self._prepared = self._transaction = None
        self._activated = False
        self._using_rhi_popup = False
        preview_event("closed", generation)
        preview_event("media_resources_released", generation)
        self.previewClosed.emit(generation)

    def closeEvent(self, event) -> None:
        self._do_close()
        super().closeEvent(event)

    def _effective_aspect_ratio(self) -> float:
        if self._current_native_size.height() > 0:
            return self._current_native_size.width() / self._current_native_size.height()
        return self._aspect_ratio_hint or 16.0 / 9.0

    def _size_for_aspect(self, max_dimension: int, aspect_ratio: float) -> QSize:
        aspect = max(0.01, float(aspect_ratio))
        base = max(1, int(max_dimension))
        return (
            QSize(base, max(1, round(base / aspect)))
            if aspect >= 1
            else QSize(max(1, round(base * aspect)), base)
        )

    def _popup_size_for_aspect(self, max_dimension: int, aspect_ratio: float) -> QSize:
        return self._size_for_aspect(max_dimension, aspect_ratio)

    def _clamp_to_screen(self, origin: QPoint, *, size=None) -> QPoint:
        anchor = self._anchor_rect.center() if self._anchor_rect is not None else self._anchor_point
        screen = (QGuiApplication.screenAt(anchor) if anchor is not None else None) or self.screen()
        if screen is None:
            return origin
        area, size = screen.availableGeometry(), size or self.size()
        return QPoint(
            max(area.x(), min(origin.x(), area.right() - size.width() + 1)),
            max(area.y(), min(origin.y(), area.bottom() - size.height() + 1)),
        )

    def _apply_layout_for_anchor(self) -> None:
        rect = self._anchor_rect
        dimension = (
            max(PREVIEW_WINDOW_DEFAULT_WIDTH, rect.width(), rect.height())
            if rect
            else PREVIEW_WINDOW_DEFAULT_WIDTH
        )
        content = self._size_for_aspect(dimension, self._effective_aspect_ratio())
        self._apply_content_size(content.width(), content.height())
        targets = [self]
        if self._rhi_popup is not None:
            self._rhi_popup.resize_preview(content)
            targets.append(self._rhi_popup)
        for target in targets:
            if rect is not None:
                origin = rect.center() - QPoint(target.width() // 2, target.height() // 2)
            elif self._anchor_point is not None:
                origin = self._anchor_point - QPoint(target._shadow_padding, target._shadow_padding)
            else:
                continue
            target.move(self._clamp_to_screen(origin, size=target.size()))
        if self._feedback_started:
            self._update_feedback_geometry()

    def _apply_content_size(self, width: int, height: int) -> None:
        self._content_size = QSize(max(1, width), max(1, height))
        pad = self._shadow_padding
        self.resize(width + 2 * pad, height + 2 * pad)
        geometry = QRect(pad, pad, width, height)
        self._placeholder.setGeometry(geometry)
        if self._frame is not None:
            if self._rhi_popup is not None and self._frame.parentWidget() is self._rhi_popup._content_frame:
                self._frame.setGeometry(QRect(0, 0, width, height))
            else:
                self._frame.setGeometry(geometry)

    def _on_native_size_changed(self, size: QSizeF) -> None:
        # Prepared dimensions are authoritative; transient decoder sizes must
        # not rotate/resize a correctly oriented popup after its first frame.
        if self._prepared is None and size.width() > 0 and size.height() > 0:
            self._current_native_size = QSizeF(size)
            self._apply_layout_for_anchor()

    def _sync_shadow(self) -> None:
        before = self._shadow_cache.generations
        self._shadow_pixmap = self._shadow_cache.get(
            self._content_size,
            self._shadow_padding,
            self._corner_radius,
            self.devicePixelRatioF(),
        )
        self._shadow_key = self._shadow_cache.key
        if before != self._shadow_cache.generations:
            preview_event("shadow_generated", self._request_generation)

    def paintEvent(self, event) -> None:
        del event
        self._sync_shadow()
        if self._shadow_pixmap is not None:
            painter = QPainter(self)
            if self._feedback_started and not self._presented:
                self._paint_feedback_shadow(painter, self, self._shadow_pixmap)
            else:
                painter.drawPixmap(0, 0, self._shadow_pixmap)
