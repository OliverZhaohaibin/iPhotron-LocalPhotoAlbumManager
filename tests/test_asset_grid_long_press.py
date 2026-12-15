from unittest.mock import patch

import pytest

pytest.importorskip("PySide6", reason="PySide6 is required for GUI tests", exc_type=ImportError)
pytest.importorskip("PySide6.QtWidgets", reason="Qt widgets not available", exc_type=ImportError)
pytest.importorskip("PySide6.QtGui", reason="Qt GUI not available", exc_type=ImportError)
pytest.importorskip("PySide6.QtTest", reason="Qt test utilities unavailable", exc_type=ImportError)

from PySide6.QtCore import QEvent, QPoint, QPointF, Qt
from PySide6.QtGui import QMouseEvent, QStandardItem, QStandardItemModel
from PySide6.QtTest import QSignalSpy

from iPhoto.gui.ui.widgets.asset_grid import AssetGrid


def _activate_long_press(grid: AssetGrid, index) -> None:
    grid._pressed_index = index
    grid._press_pos = QPoint(1, 1)
    grid._on_long_press_timeout()


def _release_event() -> QMouseEvent:
    pos = QPointF(1.0, 1.0)
    return QMouseEvent(
        QEvent.Type.MouseButtonRelease,
        pos,
        pos,
        pos,
        Qt.MouseButton.LeftButton,
        Qt.MouseButton.NoButton,
        Qt.KeyboardModifier.NoModifier,
    )


@pytest.mark.parametrize("gesture", ["click", "hold", "drag", "disabled"])
def test_only_click_reserves_a_source_before_preview_cancellation(qtbot, gesture):
    grid = AssetGrid()
    qtbot.addWidget(grid)
    model = QStandardItemModel()
    model.appendRow(QStandardItem("video"))
    grid.setModel(model)
    grid.set_preview_enabled(gesture != "disabled")
    events = []
    grid.previewClickPending.connect(lambda index: events.append(("reserve", index.row())))
    grid.previewPreparationCancelled.connect(lambda: events.append(("cancel", None)))
    grid.itemClicked.connect(lambda index: events.append(("click", index.row())))
    grid._pressed_index = model.index(0, 0)
    grid._press_pos = QPoint(1, 1)
    if gesture == "hold":
        grid._on_long_press_timeout()
    elif gesture == "drag":
        point = QPointF(20, 1)
        grid.mouseMoveEvent(QMouseEvent(QEvent.Type.MouseMove, point, point, point, Qt.NoButton,
                                        Qt.LeftButton, Qt.NoModifier))
    grid.mouseReleaseEvent(_release_event())
    if gesture == "click":
        assert events == [("reserve", 0), ("cancel", None), ("click", 0)]
    else:
        assert ("reserve", 0) not in events


def test_asset_grid_long_press_emits_preview(qtbot) -> None:
    grid = AssetGrid()
    qtbot.addWidget(grid)
    model = QStandardItemModel()
    model.appendRow(QStandardItem("item"))
    grid.setModel(model)
    index = model.index(0, 0)

    preview_spy = QSignalSpy(grid.requestPreview)
    release_spy = QSignalSpy(grid.previewReleased)

    _activate_long_press(grid, index)
    assert preview_spy.count() == 1

    grid.mouseReleaseEvent(_release_event())

    assert release_spy.count() == 1


def test_asset_grid_suppresses_first_macos_preview_leave(qtbot) -> None:
    grid = AssetGrid()
    qtbot.addWidget(grid)
    model = QStandardItemModel()
    model.appendRow(QStandardItem("item"))
    grid.setModel(model)
    index = model.index(0, 0)

    preview_spy = QSignalSpy(grid.requestPreview)
    release_spy = QSignalSpy(grid.previewReleased)
    cancel_spy = QSignalSpy(grid.previewCancelled)

    with (
        patch("iPhoto.gui.ui.widgets.asset_grid._IS_DARWIN", True),
        patch(
            "iPhoto.gui.ui.widgets.asset_grid.QApplication.mouseButtons",
            return_value=Qt.MouseButton.LeftButton,
        ),
    ):
        _activate_long_press(grid, index)
        assert preview_spy.count() == 1

        grid.leaveEvent(QEvent(QEvent.Type.Leave))

        assert cancel_spy.count() == 0

        grid.mouseReleaseEvent(_release_event())

    assert release_spy.count() == 1


@pytest.mark.parametrize("drag_to_another_tile", [False, True])
def test_windows_preview_survives_popup_leaves_while_left_button_is_held(
    qtbot, drag_to_another_tile
) -> None:
    grid = AssetGrid()
    qtbot.addWidget(grid)
    model = QStandardItemModel()
    model.appendRow(QStandardItem("first video"))
    model.appendRow(QStandardItem("second video"))
    grid.setModel(model)
    released = QSignalSpy(grid.previewReleased)
    cancelled = QSignalSpy(grid.previewCancelled)

    with (
        patch("iPhoto.gui.ui.widgets.asset_grid._IS_DARWIN", False),
        patch("iPhoto.gui.ui.widgets.asset_grid._IS_WINDOWS", True),
        patch(
            "iPhoto.gui.ui.widgets.asset_grid.QApplication.mouseButtons",
            return_value=Qt.MouseButton.LeftButton,
        ),
    ):
        _activate_long_press(grid, model.index(0, 0))
        grid.leaveEvent(QEvent(QEvent.Type.Leave))
        grid.leaveEvent(QEvent(QEvent.Type.Leave))
        assert cancelled.count() == 0

        if drag_to_another_tile:
            target = QPointF(grid.visualRect(model.index(1, 0)).center())
            grid.mouseMoveEvent(QMouseEvent(
                QEvent.Type.MouseMove, target, target, target, Qt.MouseButton.NoButton,
                Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier,
            ))

    grid.mouseReleaseEvent(_release_event())

    assert cancelled.count() == int(drag_to_another_tile)
    assert released.count() == int(not drag_to_another_tile)


def test_scroll_cancels_the_speculative_gesture_before_the_threshold(qtbot):
    grid = AssetGrid()
    qtbot.addWidget(grid)
    model = QStandardItemModel()
    model.appendRow(QStandardItem("video"))
    grid.setModel(model)
    grid._pressed_index = model.index(0, 0)
    grid._press_pos = QPoint(1, 1)
    cancelled = QSignalSpy(grid.previewPreparationCancelled)
    preview = QSignalSpy(grid.requestPreview)
    grid.scrollContentsBy(0, 10)
    grid._on_long_press_timeout()
    assert cancelled.count() == 1 and preview.count() == 0
