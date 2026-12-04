from __future__ import annotations

import time
from dataclasses import replace

from iPhoto.application.services.recognition_edit_service import (
    annotation_edit_context,
    current_identity_display_name,
)
from iPhoto.domain.recognition_edits import (
    IdentityRef,
    IdentityRenameRequest,
    IdentitySelectionRequest,
)

import pytest

pytest.importorskip("PySide6", reason="PySide6 is required for face overlay tests")

import os

from PySide6.QtCore import QEvent, QModelIndex, QPoint, QPointF, QRectF, Qt, Signal
from PySide6.QtGui import QColor, QCursor, QImage, QMouseEvent, QPalette, QPixmap
from PySide6.QtTest import QSignalSpy, QTest
from PySide6.QtWidgets import QApplication, QLabel, QWidget

from iPhoto.gui.ui.widgets.face_name_overlay import FaceNameOverlayWidget
from iPhoto.gui.ui.widgets.gl_image_viewer import GLImageViewer
from iPhoto.gui.ui.widgets.recognition_annotations import (
    RecognitionAnnotation,
    RecognitionIdentitySuggestion,
)
from iPhoto.people.repository import AssetFaceAnnotation


@pytest.fixture(scope="module")
def qapp():
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    yield app


@pytest.fixture(autouse=True)
def close_qt_widgets_after_test(qapp):
    existing_widgets = set(QApplication.topLevelWidgets())
    yield
    created_widgets = [
        widget
        for widget in QApplication.topLevelWidgets()
        if widget not in existing_widgets
    ]
    for widget in reversed(created_widgets):
        widget.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, True)
        widget.close()
    while QApplication.overrideCursor() is not None:
        QApplication.restoreOverrideCursor()
    qapp.processEvents()


def _wait_until(app: QApplication, condition, timeout_ms: int = 2000) -> None:
    """Poll condition, processing Qt events, until it's True or timeout elapses."""
    deadline = time.monotonic() + timeout_ms / 1000.0
    while not condition():
        app.processEvents()
        if time.monotonic() > deadline:
            raise AssertionError("Condition not met within timeout")


def _spy_records(spy: QSignalSpy) -> list[list[object]]:
    count = spy.count() if hasattr(spy, "count") else len(spy)
    if hasattr(spy, "at"):
        return [list(spy.at(index)) for index in range(count)]
    return [list(spy[index]) for index in range(count)]


class _FakeViewer(QWidget):
    viewTransformChanged = Signal()
    firstFrameReady = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._has_image_content = True
        self.mouse_press_count = 0
        self.mouse_release_count = 0

    def image_rect_to_viewport(
        self,
        x: float,
        y: float,
        width: float,
        height: float,
        *,
        image_width: float | None = None,
        image_height: float | None = None,
    ) -> QRectF:
        del image_width, image_height
        return QRectF(float(x), float(y), float(width), float(height))

    def has_image_content(self) -> bool:
        return self._has_image_content

    def set_has_image_content(self, value: bool) -> None:
        self._has_image_content = bool(value)

    def pixmap(self):
        if not self._has_image_content:
            return None
        return QPixmap.fromImage(QImage(1, 1, QImage.Format.Format_ARGB32))

    def mousePressEvent(self, event: QMouseEvent) -> None:  # type: ignore[override]
        self.mouse_press_count += 1
        super().mousePressEvent(event)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:  # type: ignore[override]
        self.mouse_release_count += 1
        super().mouseReleaseEvent(event)


def _make_overlay(qapp):
    surface = QWidget()
    surface.resize(420, 320)
    surface.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
    viewer = _FakeViewer(surface)
    viewer.setGeometry(0, 0, 420, 320)
    viewer.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
    overlay = FaceNameOverlayWidget(surface)
    overlay.setGeometry(surface.rect())
    overlay.set_viewer(viewer)
    surface.show()
    viewer.show()
    overlay.show()
    qapp.processEvents()
    return surface, viewer, overlay


def _move_viewer_mouse_to_overlay_point(
    qapp,
    viewer: QWidget,
    overlay: FaceNameOverlayWidget,
    point: QPointF,
) -> None:
    viewer_point = viewer.mapFromGlobal(overlay.mapToGlobal(point.toPoint()))
    QTest.mouseMove(viewer, viewer_point)
    qapp.processEvents()


def _move_widget_mouse_to_overlay_point(
    qapp,
    target: QWidget,
    overlay: FaceNameOverlayWidget,
    point: QPointF,
) -> None:
    target_point = target.mapFromGlobal(overlay.mapToGlobal(point.toPoint()))
    QTest.mouseMove(target, target_point)
    qapp.processEvents()


def _chip_center(overlay: FaceNameOverlayWidget, face_id: str = "face-1") -> QPointF:
    return overlay._states[face_id].layout.chip_rect.center()


def _chip_margin_point(overlay: FaceNameOverlayWidget, face_id: str = "face-1") -> QPointF:
    hover_rect = overlay._states[face_id].layout.hover_rect
    visual_rect = overlay._states[face_id].layout.chip_rect
    candidates = [
        QPointF(visual_rect.left() - 3.0, visual_rect.center().y()),
        QPointF(visual_rect.right() + 3.0, visual_rect.center().y()),
        QPointF(visual_rect.center().x(), visual_rect.top() - 3.0),
        QPointF(visual_rect.center().x(), visual_rect.bottom() + 3.0),
    ]
    for point in candidates:
        if hover_rect.contains(point) and not visual_rect.contains(point):
            return point
    return QPointF(hover_rect.left() + 1.0, hover_rect.center().y())


def _assert_ibeam_cursor() -> None:
    cursor = QApplication.overrideCursor()
    assert cursor is not None
    assert cursor.shape() == Qt.CursorShape.IBeamCursor


def _assert_cursor_restored() -> None:
    assert QApplication.overrideCursor() is None


def _annotation(
    *,
    face_id: str = "face-1",
    person_id: str = "person-1",
    display_name: str | None = None,
    box_x: int = 320,
    box_y: int = 220,
    box_w: int = 120,
    box_h: int = 90,
) -> AssetFaceAnnotation:
    return AssetFaceAnnotation(
        face_id=face_id,
        person_id=person_id,
        display_name=display_name,
        box_x=box_x,
        box_y=box_y,
        box_w=box_w,
        box_h=box_h,
        image_width=420,
        image_height=320,
    )


def test_face_name_overlay_shows_fallback_and_clamps_label(qapp) -> None:
    _surface, viewer, overlay = _make_overlay(qapp)
    overlay.set_annotations([_annotation(display_name=None)])
    overlay.set_overlay_active(True)
    viewer.viewTransformChanged.emit()

    layout = overlay._states["face-1"].layout
    assert layout.label_text == "unnamed"
    assert layout.chip_rect.right() <= viewer.geometry().right()
    assert layout.chip_rect.bottom() <= viewer.geometry().bottom()


def test_face_name_overlay_labels_candidate_as_pending_confirmation(qapp) -> None:
    _surface, viewer, overlay = _make_overlay(qapp)
    annotation = _annotation(display_name=None)
    annotation = AssetFaceAnnotation(
        **{**annotation.__dict__, "promotion_state": "candidate"}
    )
    overlay.set_annotations([annotation])
    overlay.set_overlay_active(True)
    viewer.viewTransformChanged.emit()

    assert overlay._states["face-1"].layout.label_text == "Pending confirmation"


def test_candidate_face_click_opens_editor_and_confirms_renamed_cluster(qapp) -> None:
    _surface, viewer, overlay = _make_overlay(qapp)
    annotation = _annotation(display_name=None)
    annotation = AssetFaceAnnotation(
        **{**annotation.__dict__, "promotion_state": "candidate"}
    )
    overlay.set_annotations([annotation])
    overlay.set_overlay_active(True)
    viewer.viewTransformChanged.emit()

    QTest.mouseClick(
        viewer,
        Qt.MouseButton.LeftButton,
        pos=viewer.mapFromGlobal(overlay.mapToGlobal(_chip_center(overlay).toPoint())),
    )
    _wait_until(qapp, lambda: overlay._editor is not None)
    overlay._editor.setText("Alice")
    spy = QSignalSpy(overlay.renameSubmitted)

    QTest.keyClick(overlay._editor, Qt.Key.Key_Return)
    qapp.processEvents()

    assert _spy_records(spy) == [
        [IdentityRenameRequest(
                annotation_edit_context("", annotation),
                "Alice",
                current_identity_display_name(annotation),
            )]
    ]
    assert overlay._states["face-1"].layout.label_text == "Pending confirmation"


def test_unassigned_pending_face_click_creates_named_identity(qapp) -> None:
    _surface, viewer, overlay = _make_overlay(qapp)
    annotation = _annotation(person_id=None, display_name=None)
    annotation = AssetFaceAnnotation(
        **{**annotation.__dict__, "promotion_state": "candidate"}
    )
    overlay.set_annotations([annotation])
    overlay.set_overlay_active(True)
    viewer.viewTransformChanged.emit()

    QTest.mouseClick(
        viewer,
        Qt.MouseButton.LeftButton,
        pos=viewer.mapFromGlobal(overlay.mapToGlobal(_chip_center(overlay).toPoint())),
    )
    _wait_until(qapp, lambda: overlay._editor is not None)
    overlay._editor.setText("Alice")
    spy = QSignalSpy(overlay.unassignedRenameSubmitted)

    QTest.keyClick(overlay._editor, Qt.Key.Key_Return)
    qapp.processEvents()

    records = _spy_records(spy)
    assert len(records) == 1
    assert records[0][0].face_id == "face-1"
    assert records[0][1] == "Alice"
    assert overlay._states["face-1"].layout.label_text == "Pending confirmation"


@pytest.mark.parametrize("is_manual", [False, True])
@pytest.mark.parametrize(
    "promotion_state", ["candidate", "eligible", "confirmed", "legacy_visible", "unknown"]
)
def test_saved_name_editor_reuses_identity_dropdown_for_all_states(
    qapp,
    promotion_state: str,
    is_manual: bool,
) -> None:
    _surface, viewer, overlay = _make_overlay(qapp)
    annotation = _annotation(display_name=None if promotion_state == "candidate" else "Bob")
    annotation = AssetFaceAnnotation(
        **{**annotation.__dict__, "promotion_state": promotion_state, "is_manual": is_manual}
    )
    overlay.set_identity_suggestions(
        [RecognitionIdentitySuggestion("person:person-a", "Alice", None, 3)]
    )
    overlay.set_annotations([annotation])
    overlay.set_overlay_active(True)
    viewer.viewTransformChanged.emit()
    overlay._start_editing("face-1")
    assert overlay._editor is not None
    assert overlay._editor._model.item(0).text() == "Alice"
    overlay._editor.setText("Ali")
    assert overlay._editor._completer.setCurrentRow(0)
    overlay._editor._completer.activated[QModelIndex].emit(
        overlay._editor._completer.currentIndex()
    )
    assert overlay._editor.text() == "Alice"
    assert overlay._editor.selected_identity_key() == "person:person-a"

    merging = promotion_state == "candidate" and not is_manual
    selection_spy = QSignalSpy(
        overlay.candidateIdentityMergeSubmitted
        if merging
        else overlay.annotationReassignmentSubmitted
    )
    other_spy = QSignalSpy(
        overlay.annotationReassignmentSubmitted
        if merging
        else overlay.candidateIdentityMergeSubmitted
    )
    rename_spy = QSignalSpy(overlay.renameSubmitted)
    QTest.keyClick(overlay._editor, Qt.Key.Key_Return)
    qapp.processEvents()

    records = _spy_records(selection_spy)
    assert len(records) == 1
    assert records[0][0] == IdentitySelectionRequest(
        annotation_edit_context("", annotation), IdentityRef("person", "person-a")
    )
    assert _spy_records(other_spy) == []
    assert _spy_records(rename_spy) == []


def test_name_editor_and_dropdown_follow_application_palette(qapp) -> None:
    original_palette = qapp.palette()
    dark_palette = QPalette(original_palette)
    dark_palette.setColor(QPalette.ColorRole.Window, QColor("#1C1C1E"))
    dark_palette.setColor(QPalette.ColorRole.WindowText, QColor("#F5F5F7"))
    dark_palette.setColor(QPalette.ColorRole.Base, QColor("#1C1C1E"))
    dark_palette.setColor(QPalette.ColorRole.Text, QColor("#F5F5F7"))
    dark_palette.setColor(QPalette.ColorRole.Highlight, QColor("#0A84FF"))
    dark_palette.setColor(QPalette.ColorRole.HighlightedText, QColor("#FFFFFF"))

    try:
        qapp.setPalette(dark_palette)
        _surface, viewer, overlay = _make_overlay(qapp)
        overlay.set_annotations([_annotation(display_name="Bob")])
        overlay.set_overlay_active(True)
        viewer.viewTransformChanged.emit()
        overlay._start_editing("face-1")
        editor = overlay._editor
        assert editor is not None

        assert "background-color: rgba(28,28,30,244)" in editor.styleSheet()
        popup = editor._completer.popup()
        assert popup is not None
        assert "background-color: rgba(28,28,30,246)" in popup.styleSheet()
        assert "color: rgba(245,245,247,235)" in popup.styleSheet()

        light_palette = QPalette(dark_palette)
        light_palette.setColor(QPalette.ColorRole.Window, QColor("#F5F5F5"))
        light_palette.setColor(QPalette.ColorRole.WindowText, QColor("#2B2B2B"))
        light_palette.setColor(QPalette.ColorRole.Base, QColor("#F5F5F5"))
        light_palette.setColor(QPalette.ColorRole.Text, QColor("#2B2B2B"))
        qapp.setPalette(light_palette)
        qapp.processEvents()

        assert "background-color: rgba(245,245,245,244)" in editor.styleSheet()
        assert "background-color: rgba(245,245,245,246)" in popup.styleSheet()
        assert "color: rgba(43,43,43,235)" in popup.styleSheet()
    finally:
        qapp.setPalette(original_palette)
        qapp.processEvents()


@pytest.mark.parametrize("selection_method", ["mouse", "keyboard"])
def test_saved_pet_name_dropdown_submits_existing_identity(
    qapp,
    selection_method: str,
) -> None:
    _surface, viewer, overlay = _make_overlay(qapp)
    annotation = RecognitionAnnotation(
        source_detection_kind="pet",
        source_annotation_id="detection-source",
        source_identity_kind="pet",
        source_identity_id="pet-source",
        canonical_identity_kind="pet",
        canonical_identity_id="pet-source",
        canonical_display_name=None,
        box_x=80,
        box_y=80,
        box_w=100,
        box_h=90,
        image_width=420,
        image_height=320,
        promotion_state="candidate",
    )
    overlay.set_identity_suggestions(
        [RecognitionIdentitySuggestion("pet:pet-existing", "Miso", None, 3)]
    )
    overlay.set_annotations([annotation])
    overlay.set_overlay_active(True)
    viewer.viewTransformChanged.emit()
    overlay._start_editing(annotation.face_id)
    editor = overlay._editor
    assert editor is not None
    editor.setText("Mis")
    editor._completer.setCompletionPrefix("Mis")
    assert editor._completer.setCurrentRow(0)

    selection_spy = QSignalSpy(overlay.candidateIdentityMergeSubmitted)
    rename_spy = QSignalSpy(overlay.renameSubmitted)
    if selection_method == "mouse":
        index = editor._completer.currentIndex()
        assert index.isValid()
        editor._completer.activated[QModelIndex].emit(index)
        qapp.processEvents()
        assert editor.selected_identity_key() == "pet:pet-existing"
        QTest.keyClick(editor, Qt.Key.Key_Return)
    else:
        assert editor._accept_current_completion()
        QTest.keyClick(editor, Qt.Key.Key_Return)
    qapp.processEvents()

    assert _spy_records(selection_spy) == [
        [
            IdentitySelectionRequest(
                annotation_edit_context("", annotation), IdentityRef("pet", "pet-existing")
            )
        ]
    ]
    assert _spy_records(rename_spy) == []


def test_saved_name_editor_only_reassigns_explicit_dropdown_selection(qapp) -> None:
    _surface, viewer, overlay = _make_overlay(qapp)
    overlay.set_identity_suggestions(
        [RecognitionIdentitySuggestion("person:person-a", "Alice", None, 3)]
    )
    overlay.set_annotations([_annotation(display_name="Bob")])
    overlay.set_overlay_active(True)
    viewer.viewTransformChanged.emit()
    overlay._start_editing("face-1")
    assert overlay._editor is not None
    overlay._editor.setText("Alice")

    selection_spy = QSignalSpy(overlay.annotationReassignmentSubmitted)
    rename_spy = QSignalSpy(overlay.renameSubmitted)
    QTest.keyClick(overlay._editor, Qt.Key.Key_Return)
    qapp.processEvents()

    assert _spy_records(selection_spy) == []
    assert _spy_records(rename_spy) == [
        [
            IdentityRenameRequest(
                annotation_edit_context("", _annotation(display_name="Bob")),
                "Alice",
                "Bob",
            )
        ]
    ]


def test_face_name_overlay_hover_updates_highlighted_face(qapp) -> None:
    surface, viewer, overlay = _make_overlay(qapp)
    overlay.set_annotations(
        [
            _annotation(face_id="face-1", box_x=40, box_y=40),
            _annotation(face_id="face-2", box_x=220, box_y=80, display_name="Julie"),
        ]
    )
    overlay.set_overlay_active(True)
    viewer.viewTransformChanged.emit()

    _move_viewer_mouse_to_overlay_point(qapp, viewer, overlay, _chip_center(overlay, "face-2"))
    _wait_until(qapp, lambda: overlay._hovered_face_id == "face-2")
    _assert_ibeam_cursor()

    QTest.mouseMove(surface, QPoint(5, 5))
    _wait_until(qapp, lambda: overlay._hovered_face_id is None)
    _assert_cursor_restored()


def test_face_name_overlay_chip_margin_is_real_ibeam_hit_target(qapp) -> None:
    _surface, viewer, overlay = _make_overlay(qapp)
    overlay.set_annotations(
        [_annotation(face_id="face-1", box_x=80, box_y=80, display_name="Julie")]
    )
    overlay.set_overlay_active(True)
    viewer.viewTransformChanged.emit()

    margin_point = _chip_margin_point(overlay, "face-1")
    global_margin_point = overlay.mapToGlobal(margin_point.toPoint())

    assert overlay._editor is None

    QTest.mouseMove(viewer, viewer.mapFromGlobal(global_margin_point))

    _wait_until(qapp, lambda: overlay._hovered_face_id == "face-1")
    _assert_ibeam_cursor()
    assert overlay._editor is None


def test_face_name_overlay_face_circle_does_not_keep_chip_hover_alive(qapp) -> None:
    _surface, viewer, overlay = _make_overlay(qapp)
    overlay.set_annotations(
        [_annotation(face_id="face-1", box_x=80, box_y=80, display_name="Julie")]
    )
    overlay.set_overlay_active(True)
    viewer.viewTransformChanged.emit()

    state = overlay._states["face-1"]
    _move_viewer_mouse_to_overlay_point(qapp, viewer, overlay, state.layout.chip_rect.center())
    _wait_until(qapp, lambda: overlay._hovered_face_id == "face-1")

    circle_center = state.layout.circle_rect.center()
    _move_viewer_mouse_to_overlay_point(qapp, viewer, overlay, circle_center)
    _wait_until(qapp, lambda: overlay._hovered_face_id is None)
    _assert_cursor_restored()

    viewer.viewTransformChanged.emit()
    qapp.processEvents()

    assert overlay._hovered_face_id is None


def test_face_name_overlay_switches_hover_between_chips(qapp) -> None:
    _surface, viewer, overlay = _make_overlay(qapp)
    overlay.set_annotations(
        [
            _annotation(face_id="face-1", box_x=40, box_y=40, display_name="Alice"),
            _annotation(face_id="face-2", box_x=220, box_y=80, display_name="Julie"),
        ]
    )
    overlay.set_overlay_active(True)
    viewer.viewTransformChanged.emit()

    first = overlay._states["face-1"]
    second = overlay._states["face-2"]

    _move_viewer_mouse_to_overlay_point(qapp, viewer, overlay, first.layout.chip_rect.center())
    _wait_until(qapp, lambda: overlay._hovered_face_id == "face-1")

    first_circle_center = first.layout.circle_rect.center()
    _move_viewer_mouse_to_overlay_point(qapp, viewer, overlay, first_circle_center)
    _wait_until(qapp, lambda: overlay._hovered_face_id is None)

    _move_viewer_mouse_to_overlay_point(qapp, viewer, overlay, second.layout.chip_rect.center())
    _wait_until(qapp, lambda: overlay._hovered_face_id == "face-2")


def test_face_name_overlay_chip_margin_survives_chip_leave(qapp) -> None:
    _surface, viewer, overlay = _make_overlay(qapp)
    overlay.set_annotations(
        [_annotation(face_id="face-1", box_x=80, box_y=80, display_name="Julie")]
    )
    overlay.set_overlay_active(True)
    viewer.viewTransformChanged.emit()

    _move_viewer_mouse_to_overlay_point(qapp, viewer, overlay, _chip_center(overlay))
    _wait_until(qapp, lambda: overlay._hovered_face_id == "face-1")

    margin_point = _chip_margin_point(overlay)
    QCursor.setPos(overlay.mapToGlobal(margin_point.toPoint()))
    QApplication.sendEvent(viewer, QEvent(QEvent.Type.Leave))

    _wait_until(qapp, lambda: overlay._hovered_face_id == "face-1")
    _assert_ibeam_cursor()


def test_face_name_overlay_parent_mouse_move_updates_chip_margin_hover(qapp) -> None:
    surface, viewer, overlay = _make_overlay(qapp)
    overlay.set_annotations(
        [_annotation(face_id="face-1", box_x=80, box_y=80, display_name="Julie")]
    )
    overlay.set_overlay_active(True)
    viewer.viewTransformChanged.emit()

    margin_point = _chip_margin_point(overlay)
    move_event = QMouseEvent(
        QEvent.Type.MouseMove,
        margin_point,
        margin_point,
        Qt.MouseButton.NoButton,
        Qt.MouseButton.NoButton,
        Qt.KeyboardModifier.NoModifier,
    )

    QApplication.sendEvent(surface, move_event)

    _wait_until(qapp, lambda: overlay._hovered_face_id == "face-1")
    _assert_ibeam_cursor()


def test_face_name_overlay_transform_refresh_uses_current_cursor(qapp) -> None:
    _surface, viewer, overlay = _make_overlay(qapp)
    overlay.set_annotations(
        [_annotation(face_id="face-1", box_x=80, box_y=80, display_name="Julie")]
    )
    overlay.set_overlay_active(True)
    viewer.viewTransformChanged.emit()
    qapp.processEvents()

    overlay._set_hovered_face_id(None)
    QCursor.setPos(overlay.mapToGlobal(_chip_center(overlay).toPoint()))
    viewer.viewTransformChanged.emit()

    _wait_until(qapp, lambda: overlay._hovered_face_id == "face-1")
    _assert_ibeam_cursor()


def test_face_name_overlay_poll_refreshes_hover_from_cursor(qapp) -> None:
    _surface, viewer, overlay = _make_overlay(qapp)
    overlay.set_annotations(
        [_annotation(face_id="face-1", box_x=80, box_y=80, display_name="Julie")]
    )
    overlay.set_overlay_active(True)
    viewer.viewTransformChanged.emit()
    overlay._set_hovered_face_id(None)

    QCursor.setPos(overlay.mapToGlobal(_chip_center(overlay).toPoint()))

    _wait_until(qapp, lambda: overlay._hovered_face_id == "face-1")
    _assert_ibeam_cursor()


def test_face_name_overlay_deactivation_restores_cursor(qapp) -> None:
    _surface, viewer, overlay = _make_overlay(qapp)
    overlay.set_annotations(
        [_annotation(face_id="face-1", box_x=80, box_y=80, display_name="Julie")]
    )
    overlay.set_overlay_active(True)
    viewer.viewTransformChanged.emit()
    _move_viewer_mouse_to_overlay_point(qapp, viewer, overlay, _chip_center(overlay))
    _wait_until(qapp, lambda: overlay._hovered_face_id == "face-1")
    _assert_ibeam_cursor()

    overlay.set_overlay_active(False)
    qapp.processEvents()

    assert overlay._hovered_face_id is None
    _assert_cursor_restored()


def test_face_name_overlay_chip_stays_above_overlay_after_activation(qapp) -> None:
    _surface, viewer, overlay = _make_overlay(qapp)
    overlay.hide()
    overlay.set_annotations([_annotation(face_id="face-1", box_x=80, box_y=80, display_name="Julie")])
    overlay.set_overlay_active(True)
    viewer.viewTransformChanged.emit()

    assert overlay._states["face-1"].layout.chip_rect.isEmpty() is False


def test_face_name_overlay_pet_annotation_uses_same_hover_path(qapp) -> None:
    surface, viewer, overlay = _make_overlay(qapp)
    annotation = RecognitionAnnotation(
        source_detection_kind="pet",
        source_annotation_id="det-1",
        source_identity_kind="pet",
        source_identity_id="pet-1",
        canonical_identity_kind="pet",
        canonical_identity_id="pet-1",
        canonical_display_name="Miso",
        box_x=80,
        box_y=80,
        box_w=120,
        box_h=90,
        image_width=420,
        image_height=320,
    )
    overlay.set_annotations([annotation])
    overlay.set_overlay_active(True)
    viewer.viewTransformChanged.emit()

    _move_viewer_mouse_to_overlay_point(
        qapp,
        viewer,
        overlay,
        overlay._states["pet:det-1"].layout.chip_rect.center(),
    )
    _wait_until(qapp, lambda: overlay._hovered_face_id == "pet:det-1")
    _assert_ibeam_cursor()

    QTest.mouseMove(surface, QPoint(5, 5))
    _wait_until(qapp, lambda: overlay._hovered_face_id is None)
    _assert_cursor_restored()


@pytest.mark.parametrize("canonical_name", ["Milo", None])
def test_stale_pet_editor_uses_pure_canonical_name(qapp, canonical_name) -> None:
    _surface, viewer, overlay = _make_overlay(qapp)
    annotation = RecognitionAnnotation(
        source_detection_kind="pet",
        source_annotation_id="det-stale",
        source_identity_kind="pet",
        source_identity_id="pet-stale",
        canonical_identity_kind="pet",
        canonical_identity_id="pet-stale",
        canonical_display_name=canonical_name,
        box_x=80,
        box_y=80,
        box_w=120,
        box_h=90,
        image_width=420,
        image_height=320,
        is_stale=True,
        stale_reason="asset_scan_failed_in_current_generation",
    )
    overlay.set_annotations([annotation])
    overlay.set_overlay_active(True)
    viewer.viewTransformChanged.emit()

    assert overlay._display_name(annotation).endswith("previous generation")
    overlay._start_editing("pet:det-stale")

    assert overlay._editor is not None
    assert overlay._editor.text() == (canonical_name or "")
    overlay._commit_editing()
    assert (
        overlay._states["pet:det-stale"].annotation.canonical_display_name
        == canonical_name
    )


def test_face_name_overlay_clicking_saved_circle_does_not_toggle_hover(qapp) -> None:
    _surface, viewer, overlay = _make_overlay(qapp)
    overlay.set_annotations([_annotation(face_id="face-1", box_x=80, box_y=80)])
    overlay.set_overlay_active(True)
    viewer.viewTransformChanged.emit()

    circle_center = overlay._states["face-1"].layout.circle_rect.center()
    viewer_point = QPointF(viewer.mapFromGlobal(overlay.mapToGlobal(circle_center.toPoint())))
    press_event = QMouseEvent(
        QEvent.Type.MouseButtonPress,
        viewer_point,
        viewer_point,
        Qt.MouseButton.LeftButton,
        Qt.MouseButton.LeftButton,
        Qt.KeyboardModifier.NoModifier,
    )
    release_event = QMouseEvent(
        QEvent.Type.MouseButtonRelease,
        viewer_point,
        viewer_point,
        Qt.MouseButton.LeftButton,
        Qt.MouseButton.NoButton,
        Qt.KeyboardModifier.NoModifier,
    )
    drag_move_event = QMouseEvent(
        QEvent.Type.MouseMove,
        viewer_point,
        viewer_point,
        Qt.MouseButton.NoButton,
        Qt.MouseButton.LeftButton,
        Qt.KeyboardModifier.NoModifier,
    )

    QApplication.sendEvent(viewer, press_event)
    QApplication.sendEvent(viewer, release_event)
    QApplication.sendEvent(viewer, press_event)
    QApplication.sendEvent(viewer, drag_move_event)
    QApplication.sendEvent(viewer, release_event)
    qapp.processEvents()

    assert overlay._hovered_face_id is None


def test_face_name_overlay_chip_click_starts_edit_without_pinning_hover(qapp) -> None:
    _surface, viewer, overlay = _make_overlay(qapp)
    overlay.set_annotations(
        [_annotation(face_id="face-1", box_x=80, box_y=80, display_name="Julie")]
    )
    overlay.set_overlay_active(True)
    viewer.viewTransformChanged.emit()

    _move_viewer_mouse_to_overlay_point(qapp, viewer, overlay, _chip_center(overlay))
    _wait_until(qapp, lambda: overlay._hovered_face_id == "face-1")

    press_count = viewer.mouse_press_count
    release_count = viewer.mouse_release_count
    QTest.mouseClick(
        viewer,
        Qt.MouseButton.LeftButton,
        pos=viewer.mapFromGlobal(overlay.mapToGlobal(_chip_center(overlay).toPoint())),
    )
    _wait_until(qapp, lambda: overlay._editor is not None)

    assert overlay._hovered_face_id is None
    assert viewer.mouse_press_count == press_count
    assert viewer.mouse_release_count == release_count


def test_face_name_overlay_foreground_widget_blocks_saved_chip_hit(qapp) -> None:
    surface, _viewer, overlay = _make_overlay(qapp)
    overlay.set_annotations(
        [_annotation(face_id="face-1", box_x=80, box_y=80, display_name="Julie")]
    )
    overlay.set_overlay_active(True)
    overlay.refresh_view_state()

    blocker = QLabel("front", surface)
    blocker.setGeometry(
        overlay._states["face-1"].layout.chip_rect.toRect().adjusted(-4, -4, 4, 4)
    )
    blocker.raise_()
    blocker.show()
    qapp.processEvents()

    chip_center = _chip_center(overlay)
    blocker_point = blocker.mapFromGlobal(overlay.mapToGlobal(chip_center.toPoint()))

    assert QApplication.widgetAt(overlay.mapToGlobal(chip_center.toPoint())) is blocker

    QTest.mouseMove(blocker, blocker_point)
    qapp.processEvents()
    assert overlay._hovered_face_id is None
    _assert_cursor_restored()

    QTest.mouseClick(blocker, Qt.MouseButton.LeftButton, pos=blocker_point)
    qapp.processEvents()

    assert overlay._editor is None


def test_face_name_overlay_clicking_second_chip_switches_editor(qapp) -> None:
    _surface, viewer, overlay = _make_overlay(qapp)
    overlay.set_annotations(
        [
            _annotation(face_id="face-1", box_x=80, box_y=80, display_name="Alice"),
            _annotation(face_id="face-2", box_x=220, box_y=80, display_name="Julie"),
        ]
    )
    overlay.set_overlay_active(True)
    viewer.viewTransformChanged.emit()

    QTest.mouseClick(
        viewer,
        Qt.MouseButton.LeftButton,
        pos=viewer.mapFromGlobal(overlay.mapToGlobal(_chip_center(overlay, "face-1").toPoint())),
    )
    _wait_until(qapp, lambda: overlay._editing_face_id == "face-1")

    QTest.mouseClick(
        viewer,
        Qt.MouseButton.LeftButton,
        pos=viewer.mapFromGlobal(overlay.mapToGlobal(_chip_center(overlay, "face-2").toPoint())),
    )
    _wait_until(qapp, lambda: overlay._editing_face_id == "face-2")

    assert overlay._editor is not None
    assert overlay._editor.text() == "Julie"


def test_face_name_overlay_empty_click_reaches_viewer(qapp) -> None:
    _surface, viewer, overlay = _make_overlay(qapp)
    overlay.set_annotations(
        [_annotation(face_id="face-1", box_x=80, box_y=80, display_name="Julie")]
    )
    overlay.set_overlay_active(True)
    viewer.viewTransformChanged.emit()

    QTest.mouseClick(viewer, Qt.MouseButton.LeftButton, pos=QPoint(5, 5))
    qapp.processEvents()

    assert overlay._editor is None
    assert viewer.mouse_press_count == 1
    assert viewer.mouse_release_count == 1


@pytest.mark.parametrize(
    ("entered_text", "expected_name"),
    [
        ("  Alice  ", "Alice"),
        ("   ", None),
    ],
)
def test_face_name_overlay_commits_entered_name(qapp, entered_text: str, expected_name: str | None) -> None:
    _surface, viewer, overlay = _make_overlay(qapp)
    overlay.set_annotations([_annotation(display_name="Bob")])
    overlay.set_overlay_active(True)
    viewer.viewTransformChanged.emit()

    QTest.mouseClick(
        viewer,
        Qt.MouseButton.LeftButton,
        pos=viewer.mapFromGlobal(overlay.mapToGlobal(_chip_center(overlay).toPoint())),
    )
    _wait_until(qapp, lambda: overlay._editor is not None)
    overlay._editor.setText(entered_text)

    spy = QSignalSpy(overlay.renameSubmitted)
    QTest.keyClick(overlay._editor, Qt.Key.Key_Return)
    qapp.processEvents()

    assert _spy_records(spy) == [
        [
            IdentityRenameRequest(
                annotation_edit_context("", _annotation(display_name="Bob")),
                expected_name,
                "Bob",
            )
        ]
    ]
    assert overlay._states["face-1"].layout.label_text == "Bob"


def test_face_name_overlay_identity_suggestions_mix_people_and_pets(qapp) -> None:
    _surface, _viewer, overlay = _make_overlay(qapp)

    overlay.set_identity_suggestions(
        [
            RecognitionIdentitySuggestion("person:person-a", "Miso", None, 2),
            RecognitionIdentitySuggestion("pet:pet-a", "Miso", None, 3),
        ]
    )
    overlay.start_manual_face()
    assert overlay._manual_editor is not None

    model = overlay._manual_editor._model
    assert [model.item(row).text() for row in range(model.rowCount())] == ["Miso", "Miso"]
    assert [model.item(row).data(Qt.ItemDataRole.UserRole) for row in range(model.rowCount())] == [
        "person:person-a",
        "pet:pet-a",
    ]
    assert all("pet:" not in model.item(row).text() for row in range(model.rowCount()))
    overlay.clear_manual_face_draft()
    qapp.processEvents()


def test_annotation_sync_preserves_manual_draft_and_existing_states(qapp) -> None:
    _surface, _viewer, overlay = _make_overlay(qapp)
    existing = _annotation(display_name="Existing")
    overlay.set_annotations([existing])
    state = overlay._states[existing.face_id]
    overlay.start_manual_face()
    editor = overlay._manual_editor
    draft = overlay._manual_draft
    editor.setText("Alice")
    overlay.set_manual_face_busy(True)

    overlay.sync_annotations([replace(existing, display_name="Updated")])

    assert overlay._states[existing.face_id] is state
    assert state.layout.label_text == "Updated"
    assert overlay._manual_draft is draft
    assert overlay._manual_editor is editor
    assert editor.text() == "Alice"
    assert not editor.isEnabled()


@pytest.mark.parametrize("promotion_state", ["candidate", "confirmed"])
@pytest.mark.parametrize("suggestion_refresh", ["unchanged", "renamed", "removed"])
def test_annotation_refresh_preserves_explicit_identity_selection(
    qapp, promotion_state: str, suggestion_refresh: str,
) -> None:
    _surface, _viewer, overlay = _make_overlay(qapp)
    annotation = replace(_annotation(display_name="Alice"), promotion_state=promotion_state)
    suggestions = [RecognitionIdentitySuggestion("person:bob", "Bob", None, 3)]
    overlay.set_identity_suggestions(suggestions)
    overlay.set_annotations([annotation])
    overlay.set_overlay_active(True)
    overlay._start_editing(annotation.face_id)
    editor = overlay._editor
    assert editor is not None
    editor._handle_completion_activated(editor._model.index(0, 0))

    if suggestion_refresh == "renamed":
        suggestions = [replace(suggestions[0], name="Robert")]
    elif suggestion_refresh == "removed":
        suggestions = []
    overlay.set_identity_suggestions(suggestions)
    overlay.sync_annotations([annotation])

    assert overlay._editor is editor
    selection_spy = QSignalSpy(
        overlay.candidateIdentityMergeSubmitted
        if promotion_state == "candidate"
        else overlay.annotationReassignmentSubmitted
    )
    rename_spy = QSignalSpy(overlay.renameSubmitted)
    QTest.keyClick(editor, Qt.Key.Key_Return)
    qapp.processEvents()

    assert _spy_records(selection_spy) == [[IdentitySelectionRequest(
        annotation_edit_context("", annotation), IdentityRef("person", "bob"),
    )]]
    assert _spy_records(rename_spy) == []


def test_saved_manual_face_keeps_its_circle_across_annotation_sync(qapp) -> None:
    _surface, _viewer, overlay = _make_overlay(qapp)
    overlay.start_manual_face()
    face = _annotation(face_id="saved-manual", display_name="Alice")

    overlay.sync_annotations([face])
    overlay.finish_manual_face(face.face_id)
    overlay.sync_annotations([face])

    assert overlay._manual_draft is None
    assert overlay._manual_editor is None
    assert overlay._recent_manual_face_id == face.face_id
    assert overlay._states[face.face_id].layout.label_text == "Alice"
    assert not overlay._states[face.face_id].layout.circle_rect.isEmpty()
    overlay.clear_annotations()
    assert overlay._recent_manual_face_id is None


def test_manual_face_submission_preserves_selected_pet_identity(qapp) -> None:
    _surface, _viewer, overlay = _make_overlay(qapp)
    overlay.set_identity_suggestions(
        [
            RecognitionIdentitySuggestion("person:person-a", "Miso", None, 2),
            RecognitionIdentitySuggestion("pet:pet-a", "Miso", None, 3),
        ]
    )
    overlay.start_manual_face()
    assert overlay._manual_editor is not None
    overlay._manual_editor.setText("Miso")
    assert overlay._manual_editor._completer.setCurrentRow(1)
    overlay._manual_editor._handle_completion_activated(
        overlay._manual_editor._completer.currentIndex()
    )
    overlay.set_identity_suggestions(
        [
            RecognitionIdentitySuggestion("pet:pet-a", "Miso", None, 4),
            RecognitionIdentitySuggestion("person:person-a", "Miso", None, 2),
        ]
    )

    spy = QSignalSpy(overlay.manualFaceSubmitted)
    QTest.keyClick(overlay._manual_editor, Qt.Key.Key_Return)
    qapp.processEvents()

    records = _spy_records(spy)
    assert len(records) == 1
    payload = records[0][0]
    assert payload["identity_key"] == "pet:pet-a"
    assert payload["person_id"] is None
    assert payload["name"] == "Miso"
    overlay.set_manual_face_busy(False)
    overlay.clear_manual_face_draft()
    qapp.processEvents()


def test_manual_face_submission_leaves_ambiguous_typed_name_unlinked(qapp) -> None:
    _surface, _viewer, overlay = _make_overlay(qapp)
    overlay.set_identity_suggestions(
        [
            RecognitionIdentitySuggestion("person:person-a", "Miso", None, 2),
            RecognitionIdentitySuggestion("pet:pet-a", "Miso", None, 3),
        ]
    )
    overlay.start_manual_face()
    assert overlay._manual_editor is not None
    overlay._manual_editor.setText("Miso")

    spy = QSignalSpy(overlay.manualFaceSubmitted)
    QTest.keyClick(overlay._manual_editor, Qt.Key.Key_Return)
    qapp.processEvents()

    records = _spy_records(spy)
    assert len(records) == 1
    payload = records[0][0]
    assert payload["identity_key"] is None
    assert payload["person_id"] is None
    overlay.set_manual_face_busy(False)
    overlay.clear_manual_face_draft()
    qapp.processEvents()


def test_face_name_overlay_escape_and_focus_loss_cancel_edit(qapp) -> None:
    surface, viewer, overlay = _make_overlay(qapp)
    overlay.set_annotations([_annotation(display_name="Bob", box_x=60, box_y=70)])
    overlay.set_overlay_active(True)
    viewer.viewTransformChanged.emit()

    QTest.mouseClick(
        viewer,
        Qt.MouseButton.LeftButton,
        pos=viewer.mapFromGlobal(overlay.mapToGlobal(_chip_center(overlay).toPoint())),
    )
    _wait_until(qapp, lambda: overlay._editor is not None)
    overlay._editor.setText("Alice")
    QTest.keyClick(overlay._editor, Qt.Key.Key_Escape)
    _wait_until(qapp, lambda: overlay._editor is None)
    assert overlay._states["face-1"].layout.label_text == "Bob"

    QTest.mouseClick(
        viewer,
        Qt.MouseButton.LeftButton,
        pos=viewer.mapFromGlobal(overlay.mapToGlobal(_chip_center(overlay).toPoint())),
    )
    _wait_until(qapp, lambda: overlay._editor is not None)
    overlay._editor.setText("Charlie")
    surface.setFocus(Qt.FocusReason.OtherFocusReason)
    QTest.qWait(10)
    _wait_until(qapp, lambda: overlay._editor is None)
    assert overlay._states["face-1"].layout.label_text == "Bob"


def test_face_name_overlay_stays_visible_even_if_viewer_is_hidden_when_activated(qapp) -> None:
    _surface, viewer, overlay = _make_overlay(qapp)
    viewer.hide()
    overlay.set_annotations([_annotation(display_name="Bob")])
    overlay.set_overlay_active(True)

    assert overlay.isVisible() is True
    assert overlay._states["face-1"].layout.chip_rect.isEmpty() is False


def test_face_name_overlay_waits_for_loaded_image_before_showing_labels(qapp) -> None:
    _surface, viewer, overlay = _make_overlay(qapp)
    viewer.set_has_image_content(False)
    overlay.set_annotations([_annotation(display_name="Bob", box_x=80, box_y=60)])
    overlay.set_overlay_active(True)

    assert overlay.isVisible() is False or overlay._states["face-1"].layout.chip_rect.isEmpty()
    assert overlay._states["face-1"].layout.chip_rect.isEmpty()

    viewer.set_has_image_content(True)
    viewer.viewTransformChanged.emit()

    _wait_until(qapp, lambda: overlay.isVisible())
    assert overlay._states["face-1"].layout.chip_rect.isEmpty() is False
    assert overlay._states["face-1"].layout.chip_rect.topLeft() != QPointF(0, 0)


def test_face_name_overlay_first_frame_ready_refreshes_deferred_labels(qapp) -> None:
    _surface, viewer, overlay = _make_overlay(qapp)
    viewer.set_has_image_content(False)
    overlay.set_annotations([_annotation(display_name="Bob", box_x=80, box_y=60)])
    overlay.set_overlay_active(True)

    assert overlay._states["face-1"].layout.chip_rect.isEmpty()

    viewer.set_has_image_content(True)
    viewer.firstFrameReady.emit()

    _wait_until(qapp, lambda: overlay.isVisible() and not overlay._states["face-1"].layout.chip_rect.isEmpty())
    assert overlay._states["face-1"].layout.chip_rect.topLeft() != QPointF(0, 0)


def test_face_name_overlay_recovers_when_startup_annotation_precedes_texture(qapp) -> None:
    surface = QWidget()
    surface.resize(420, 320)
    viewer = GLImageViewer(surface)
    viewer.setGeometry(0, 0, 420, 320)
    overlay = FaceNameOverlayWidget(surface)
    overlay.setGeometry(surface.rect())
    overlay.set_viewer(viewer)
    surface.show()
    viewer.show()
    overlay.show()
    qapp.processEvents()

    overlay.set_annotations([_annotation(display_name="Bob", box_x=80, box_y=60)])
    overlay.set_overlay_active(True)

    assert overlay._states["face-1"].layout.chip_rect.isEmpty()

    image = QImage(420, 320, QImage.Format.Format_ARGB32)
    image.fill(0xFF000000)
    viewer.set_image(image, {}, image_source="startup-still")
    qapp.processEvents()

    _wait_until(qapp, lambda: overlay.isVisible() and not overlay._states["face-1"].layout.chip_rect.isEmpty())
    assert overlay._states["face-1"].layout.face_rect.isEmpty() is False
    assert overlay._states["face-1"].layout.chip_rect.topLeft() != QPointF(0, 0)

    _move_viewer_mouse_to_overlay_point(qapp, viewer, overlay, _chip_center(overlay))
    _wait_until(qapp, lambda: overlay._hovered_face_id == "face-1")

    QTest.mouseMove(surface, QPoint(5, 5))
    _wait_until(qapp, lambda: overlay._hovered_face_id is None)


def test_manual_face_draft_drag_moves_circle_without_falling_through(qapp) -> None:
    _surface, viewer, overlay = _make_overlay(qapp)
    overlay.set_overlay_active(True)
    overlay.start_manual_face()
    qapp.processEvents()

    assert overlay._manual_draft is not None
    assert overlay._manual_editor is not None
    assert overlay._manual_editor.hasFocus() is False
    original_center = QPointF(overlay._manual_draft.center)
    circle_center = overlay._manual_circle_rect().center()
    moved_center = QPointF(circle_center.x() + 36.0, circle_center.y() + 24.0)

    press_event = QMouseEvent(
        QEvent.Type.MouseButtonPress,
        circle_center,
        circle_center,
        Qt.MouseButton.LeftButton,
        Qt.MouseButton.LeftButton,
        Qt.KeyboardModifier.NoModifier,
    )
    move_event = QMouseEvent(
        QEvent.Type.MouseMove,
        moved_center,
        moved_center,
        Qt.MouseButton.NoButton,
        Qt.MouseButton.LeftButton,
        Qt.KeyboardModifier.NoModifier,
    )
    release_event = QMouseEvent(
        QEvent.Type.MouseButtonRelease,
        moved_center,
        moved_center,
        Qt.MouseButton.LeftButton,
        Qt.MouseButton.NoButton,
        Qt.KeyboardModifier.NoModifier,
    )

    QApplication.sendEvent(overlay, press_event)
    QApplication.sendEvent(overlay, move_event)
    QApplication.sendEvent(overlay, release_event)
    qapp.processEvents()

    assert overlay._manual_draft.center != original_center
    assert overlay._manual_draft.center.x() > original_center.x()
    assert overlay._manual_draft.center.y() > original_center.y()
    assert overlay._drag_mode is None


def test_manual_face_press_does_not_clear_draft_when_editor_loses_focus(qapp) -> None:
    _surface, _viewer, overlay = _make_overlay(qapp)
    overlay.set_overlay_active(True)
    overlay.start_manual_face()
    qapp.processEvents()

    assert overlay._manual_editor is not None
    assert overlay._manual_draft is not None
    overlay._manual_editor.setText("Alice")
    overlay._manual_editor.setFocus(Qt.FocusReason.OtherFocusReason)
    qapp.processEvents()

    circle_center = overlay._manual_circle_rect().center()
    press_event = QMouseEvent(
        QEvent.Type.MouseButtonPress,
        circle_center,
        circle_center,
        Qt.MouseButton.LeftButton,
        Qt.MouseButton.LeftButton,
        Qt.KeyboardModifier.NoModifier,
    )

    QApplication.sendEvent(overlay, press_event)
    qapp.processEvents()

    assert overlay._manual_draft is not None
    assert overlay._manual_editor is not None
    assert overlay._drag_mode == "move"


@pytest.mark.parametrize("state", ["candidate", "confirmed"])
def test_selecting_current_identity_is_strict_noop(qapp, state):
    _surface, viewer, overlay = _make_overlay(qapp)
    record = replace(_annotation(display_name="Alice"), promotion_state=state)
    overlay.set_annotations([record])
    overlay.set_identity_suggestions(
        [RecognitionIdentitySuggestion("person:person-1", "Alice", None)]
    )
    overlay.set_overlay_active(True)
    viewer.viewTransformChanged.emit()
    overlay._start_editing("face-1")
    spies = [
        QSignalSpy(signal)
        for signal in (
            overlay.renameSubmitted,
            overlay.annotationReassignmentSubmitted,
            overlay.candidateIdentityMergeSubmitted,
        )
    ]
    overlay._editor._handle_completion_activated(overlay._editor._model.index(0, 0))
    QTest.keyClick(overlay._editor, Qt.Key.Key_Return)
    qapp.processEvents()
    assert all(_spy_records(spy) == [] for spy in spies)
    assert overlay._states["face-1"].annotation == record
    assert overlay._editor is None


def test_cancel_discards_selection_and_scope_hint(qapp):
    _surface, viewer, overlay = _make_overlay(qapp)
    record = _annotation(display_name="Alice")
    overlay.set_annotations([record])
    overlay.set_identity_suggestions([RecognitionIdentitySuggestion("person:b", "Bob", None)])
    overlay.set_overlay_active(True)
    viewer.viewTransformChanged.emit()
    overlay._start_editing("face-1")
    spy = QSignalSpy(overlay.annotationReassignmentSubmitted)
    overlay._editor._handle_completion_activated(overlay._editor._model.index(0, 0))
    QTest.keyClick(overlay._editor, Qt.Key.Key_Escape)
    qapp.processEvents()
    assert _spy_records(spy) == []
    assert overlay._states["face-1"].annotation == record


@pytest.mark.parametrize("source_kind", ["person", "pet"])
def test_cross_kind_unnamed_identity_stays_unnamed_in_label_and_editor(qapp, source_kind):
    _surface, viewer, overlay = _make_overlay(qapp)
    target_kind = "pet" if source_kind == "person" else "person"
    annotation = RecognitionAnnotation(
        source_detection_kind=source_kind,
        source_annotation_id="detection-source",
        source_identity_kind=source_kind,
        source_identity_id="source",
        canonical_identity_kind=target_kind,
        canonical_identity_id="target",
        canonical_display_name=None,
        box_x=80,
        box_y=80,
        box_w=100,
        box_h=90,
        image_width=420,
        image_height=320,
        promotion_state="confirmed",
    )
    overlay.set_annotations([annotation])
    overlay.set_overlay_active(True)
    viewer.viewTransformChanged.emit()
    assert overlay._states[annotation.face_id].layout.label_text == "unnamed"
    overlay._start_editing(annotation.face_id)
    assert overlay._editor.text() == ""
    overlay._editor.setText("Alice")
    spy = QSignalSpy(overlay.renameSubmitted)
    QTest.keyClick(overlay._editor, Qt.Key.Key_Return)
    qapp.processEvents()
    assert _spy_records(spy) == [[IdentityRenameRequest(
        annotation_edit_context("", annotation), "Alice", None
    )]]
