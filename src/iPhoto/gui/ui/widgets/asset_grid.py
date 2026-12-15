"""Interactive asset grid with click, long-press, and drop handling."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Callable, List, Optional, Type

from PySide6.QtCore import QModelIndex, QPersistentModelIndex, QPoint, QTimer, Qt, Signal
from PySide6.QtGui import QDragEnterEvent, QDragMoveEvent, QDropEvent, QMouseEvent, QWheelEvent
from PySide6.QtWidgets import QApplication, QListView

from ....config import LONG_PRESS_THRESHOLD_MS
from .gallery_scroll_controller import AssetScrollController, GalleryScrollController

_IS_DARWIN = sys.platform == "darwin"
_IS_WINDOWS = sys.platform == "win32"


class AssetGrid(QListView):
    """Grid view that distinguishes between clicks and long presses."""

    # ``QModelIndex`` provides a precise Qt meta-type that aligns with all
    # slots consuming the signal.  Nuitka requires this explicit annotation so
    # it can match the signal signature without falling back to ``object``.
    itemClicked = Signal(QModelIndex)
    requestPreview = Signal(QModelIndex)
    previewProbeRequested = Signal(QModelIndex)
    previewClickPending = Signal(QModelIndex)
    previewPreparationCancelled = Signal()
    previewReleased = Signal()
    previewCancelled = Signal()
    visibleRowsChanged = Signal(int, int)
    viewportStateChanged = Signal(object)
    modelAboutToChange = Signal(object)
    modelChanged = Signal(object)
    viewportVisibilityChanged = Signal(bool)

    _DRAG_CANCEL_THRESHOLD = 6

    def __init__(
        self,
        parent=None,
        *,
        scroll_controller_type: Type[AssetScrollController] = GalleryScrollController,
    ) -> None:  # type: ignore[override]
        super().__init__(parent)
        self._press_timer = QTimer(self)
        self._press_timer.setSingleShot(True)
        self._press_timer.timeout.connect(self._on_long_press_timeout)
        self._pressed_index: Optional[QPersistentModelIndex] = None
        self._press_pos: Optional[QPoint] = None
        self._long_press_active = False
        self._suppress_next_preview_leave = False
        self._update_timer = QTimer(self)
        self._update_timer.setSingleShot(True)
        self._update_timer.setInterval(0)
        self._update_timer.timeout.connect(self._emit_visible_rows)
        self._visible_range: Optional[tuple[int, int]] = None
        self._model = None
        self._external_drop_enabled = False
        self._drop_handler: Optional[Callable[[List[Path]], None]] = None
        self._drop_validator: Optional[Callable[[List[Path]], bool]] = None
        self._preview_enabled = True
        self._scroll_controller = scroll_controller_type(
            self,
            self._schedule_visible_rows_update,
        )

    # ------------------------------------------------------------------
    # Mouse event handling
    # ------------------------------------------------------------------
    def mousePressEvent(self, event: QMouseEvent) -> None:  # type: ignore[override]
        if event.button() == Qt.MouseButton.LeftButton:
            viewport_pos = self._viewport_pos(event)
            index = self.indexAt(viewport_pos)
            if index.isValid():
                self._pressed_index = QPersistentModelIndex(index)
                self._press_pos = QPoint(viewport_pos)
                self._long_press_active = False
                self._press_timer.stop()
                if self._preview_enabled:
                    self.previewProbeRequested.emit(index)
                    self._press_timer.start(LONG_PRESS_THRESHOLD_MS)
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event: QMouseEvent) -> None:  # type: ignore[override]
        if self._press_pos is not None and not self._long_press_active:
            viewport_pos = self._viewport_pos(event)
            if (viewport_pos - self._press_pos).manhattanLength() > self._DRAG_CANCEL_THRESHOLD:
                self._cancel_pending_long_press()
        elif self._long_press_active and self._pressed_index is not None:
            viewport_pos = self._viewport_pos(event)
            index = self.indexAt(viewport_pos)
            if not index.isValid() or index != self._pressed_index:
                self.previewCancelled.emit()
                self._reset_state()
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:  # type: ignore[override]
        if event.button() != Qt.MouseButton.LeftButton:
            super().mouseReleaseEvent(event)
            return
        was_long_press = self._long_press_active
        index = self._pressed_index
        if not was_long_press and index is not None and index.isValid() and self._preview_enabled:
            self.previewClickPending.emit(QModelIndex(index))
        self._cancel_pending_long_press()
        if index is not None:
            if was_long_press:
                self.previewReleased.emit()
            elif index.isValid():
                self.itemClicked.emit(QModelIndex(index))
        super().mouseReleaseEvent(event)

    def leaveEvent(self, event) -> None:  # type: ignore[override]
        if self._long_press_active:
            if self._should_suppress_preview_leave():
                self._suppress_next_preview_leave = False
                super().leaveEvent(event)
                return
            self.previewCancelled.emit()
        self._cancel_pending_long_press()
        super().leaveEvent(event)

    def showEvent(self, event) -> None:  # type: ignore[override]
        super().showEvent(event)
        self._scroll_controller.resume()
        self.viewportVisibilityChanged.emit(True)
        QTimer.singleShot(0, self._schedule_visible_rows_update)

    def hideEvent(self, event) -> None:  # type: ignore[override]
        self.previewCancelled.emit()
        self._cancel_pending_long_press()
        self._update_timer.stop()
        self._scroll_controller.suspend()
        self.viewportVisibilityChanged.emit(False)
        super().hideEvent(event)

    def schedule_viewport_publish(self) -> None:
        self._schedule_visible_rows_update()

    # ------------------------------------------------------------------
    # Preview configuration
    # ------------------------------------------------------------------
    def set_preview_enabled(self, enabled: bool) -> None:
        """Enable or disable the long-press preview workflow."""

        self._preview_enabled = bool(enabled)
        if not self._preview_enabled:
            self.previewCancelled.emit()
            self._cancel_pending_long_press()

    def preview_enabled(self) -> bool:
        """Return ``True`` when long-press previews are currently allowed."""

        return self._preview_enabled

    # ------------------------------------------------------------------
    # External file drop configuration
    # ------------------------------------------------------------------
    def configure_external_drop(
        self,
        *,
        handler: Optional[Callable[[List[Path]], None]] = None,
        validator: Optional[Callable[[List[Path]], bool]] = None,
    ) -> None:
        """Enable or disable external drop support for the grid view.

        Parameters
        ----------
        handler:
            Callable invoked when a valid drop operation completes.  When
            ``None`` the grid reverts to its default behaviour and external
            drops are ignored entirely.
        validator:
            Optional callable used to preflight an incoming drag.  The
            validator receives the list of candidate file paths and returns
            ``True`` to accept the drag or ``False`` to reject it.  When left
            unspecified every drop that provides at least one local file is
            considered acceptable.
        """

        self._drop_handler = handler
        self._drop_validator = validator
        self._external_drop_enabled = handler is not None
        self.setAcceptDrops(self._external_drop_enabled)
        # The visual items live inside the viewport object, so we must enable drops there
        # as well; otherwise Qt will refuse to deliver drag/drop events to the grid.
        self.viewport().setAcceptDrops(self._external_drop_enabled)

    def resizeEvent(self, event) -> None:  # type: ignore[override]
        super().resizeEvent(event)
        self._schedule_visible_rows_update()

    def scrollContentsBy(self, dx: int, dy: int) -> None:  # type: ignore[override]
        if dx or dy:
            self.previewCancelled.emit()
            self._cancel_pending_long_press()
        super().scrollContentsBy(dx, dy)
        self._schedule_visible_rows_update()

    def wheelEvent(self, event: QWheelEvent) -> None:  # type: ignore[override]
        if self._scroll_controller.handle_wheel(event):
            return
        super().wheelEvent(event)

    def dragEnterEvent(self, event: QDragEnterEvent) -> None:  # type: ignore[override]
        if not self._external_drop_enabled:
            super().dragEnterEvent(event)
            return
        paths = self._extract_local_files(event)
        if not paths:
            event.ignore()
            return
        if self._drop_validator is not None and not self._drop_validator(paths):
            event.ignore()
            return
        event.setDropAction(Qt.DropAction.CopyAction)
        event.accept()

    def dragMoveEvent(self, event: QDragMoveEvent) -> None:  # type: ignore[override]
        if not self._external_drop_enabled:
            super().dragMoveEvent(event)
            return
        paths = self._extract_local_files(event)
        if not paths:
            event.ignore()
            return
        if self._drop_validator is not None and not self._drop_validator(paths):
            event.ignore()
            return
        event.setDropAction(Qt.DropAction.CopyAction)
        event.accept()

    def dropEvent(self, event: QDropEvent) -> None:  # type: ignore[override]
        if not self._external_drop_enabled or self._drop_handler is None:
            super().dropEvent(event)
            return
        paths = self._extract_local_files(event)
        if not paths:
            event.ignore()
            return
        if self._drop_validator is not None and not self._drop_validator(paths):
            event.ignore()
            return
        event.setDropAction(Qt.DropAction.CopyAction)
        event.accept()
        self._drop_handler(paths)

    def setModel(self, model) -> None:  # type: ignore[override]
        previous_model = self._model
        if model is not previous_model:
            self._cancel_pending_long_press()
        self.modelAboutToChange.emit(previous_model)
        if self._model is not None:
            try:
                self._model.modelAboutToBeReset.disconnect(self._cancel_preview_for_reset)
            except (RuntimeError, TypeError):
                pass
            try:
                self._model.modelReset.disconnect(self._schedule_visible_rows_update)
            except (RuntimeError, TypeError):
                pass
            try:
                self._model.rowsInserted.disconnect(self._schedule_visible_rows_update)
            except (RuntimeError, TypeError):
                pass
            try:
                self._model.rowsRemoved.disconnect(self._schedule_visible_rows_update)
            except (RuntimeError, TypeError):
                pass
        super().setModel(model)
        self._model = model
        if model is not None:
            model.modelAboutToBeReset.connect(self._cancel_preview_for_reset)
            model.modelReset.connect(self._schedule_visible_rows_update)
            model.rowsInserted.connect(self._schedule_visible_rows_update)
            model.rowsRemoved.connect(self._schedule_visible_rows_update)
        self._schedule_visible_rows_update()
        self.modelChanged.emit(model)

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------
    def _cancel_preview_for_reset(self) -> None:
        self.previewCancelled.emit()
        self._cancel_pending_long_press()

    def mouseDoubleClickEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self._cancel_preview_for_reset()
        super().mouseDoubleClickEvent(event)

    def _cancel_pending_long_press(self) -> None:
        self.previewPreparationCancelled.emit()
        self.clear_press()

    def clear_press(self) -> None:
        """Forget a retired gesture so neither timeout nor release can route it."""
        self._press_timer.stop()
        self._reset_state()

    def _reset_state(self) -> None:
        self._long_press_active = False
        self._pressed_index = None
        self._press_pos = None
        self._suppress_next_preview_leave = False

    def _on_long_press_timeout(self) -> None:
        if not self._preview_enabled:
            self._reset_state()
            return
        if self._pressed_index is not None and self._pressed_index.isValid():
            self._long_press_active = True
            self._suppress_next_preview_leave = _IS_DARWIN
            self.requestPreview.emit(QModelIndex(self._pressed_index))

    def _should_suppress_preview_leave(self) -> bool:
        # Windows preview tools can change the hover target while the grid
        # still receives the held press's mouse moves and eventual release.
        suppress_leave = self._suppress_next_preview_leave if _IS_DARWIN else _IS_WINDOWS
        return suppress_leave and bool(QApplication.mouseButtons() & Qt.MouseButton.LeftButton)

    def _schedule_visible_rows_update(self) -> None:
        if self.isVisible() and not self._update_timer.isActive():
            self._update_timer.start()

    def _viewport_pos(self, event: QMouseEvent) -> QPoint:
        """Return the event position mapped into viewport coordinates."""

        viewport = self.viewport()

        def _validated(point: Optional[QPoint]) -> Optional[QPoint]:
            if point is None:
                return None
            if viewport.rect().contains(point):
                return point
            return None

        if hasattr(event, "position"):
            candidate = _validated(event.position().toPoint())
            if candidate is not None:
                return candidate

        if hasattr(event, "pos"):
            candidate = _validated(event.pos())
            if candidate is not None:
                return candidate

        global_point: Optional[QPoint] = None

        global_position = getattr(event, "globalPosition", None)
        if callable(global_position):
            global_point = global_position().toPoint()
        elif global_position is not None:
            global_point = global_position.toPoint()

        if global_point is None and hasattr(event, "globalPos"):
            global_point = event.globalPos()

        if global_point is not None:
            mapped = viewport.mapFromGlobal(global_point)
            candidate = _validated(mapped)
            if candidate is not None:
                return candidate

        # Fallback for any other exotic QMouseEvent implementations. At this point
        # we have no reliable coordinate system information, so best-effort return
        # of the event's integer components is the safest option.
        return QPoint(event.x(), event.y())

    def _emit_visible_rows(self) -> None:
        if not self.isVisible():
            return
        model = self.model()
        if model is None:
            return
        row_count = model.rowCount()
        if row_count == 0:
            if self._visible_range is not None:
                self._visible_range = None
            return
        state = self._scroll_controller.viewport_state(row_count)
        if state is None:
            return
        first, last = state.visible_first, state.visible_last

        visible_range = (first, last)
        if self._visible_range != visible_range:
            self._visible_range = visible_range
            self.visibleRowsChanged.emit(first, last)
        self.viewportStateChanged.emit(state)

    def _extract_local_files(self, event: QDropEvent | QDragEnterEvent | QDragMoveEvent) -> List[Path]:
        """Return all unique local file paths advertised by *event*.

        The helper normalises the reported URLs, discards remote resources, and
        guarantees deterministic ordering so validators can rely on stable
        inputs.  ``Path.resolve`` is intentionally avoided here to keep the
        method lightweight; callers that require canonical paths can resolve
        them as needed.
        """

        mime = event.mimeData()
        if mime is None:
            return []
        urls = getattr(mime, "urls", None)
        if not callable(urls):
            return []
        seen: set[Path] = set()
        paths: List[Path] = []
        for url in urls():
            if not url.isLocalFile():
                continue
            local = Path(url.toLocalFile()).expanduser()
            if local in seen:
                continue
            seen.add(local)
            paths.append(local)
        return paths
