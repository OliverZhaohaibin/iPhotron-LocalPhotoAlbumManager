from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from PySide6.QtCore import QModelIndex, QObject, QPoint, QRect, Qt, Signal
from PySide6.QtGui import QStandardItemModel, QStandardItem
from PySide6.QtTest import QTest

from iPhoto.application.services.foreground_activity import ForegroundActivity
from iPhoto.application.services.video_preparation_service import (
    PreparedVideo,
    ResolvedVideoSource,
    VideoPreparationRequest,
)
from iPhoto.domain.video_metadata import FileRevision, VideoMetadata
from iPhoto.gui.detail_render_coordinator import DetailRenderState
from iPhoto.gui.ui.controllers.preview_controller import PreviewController
from iPhoto.gui.ui.models.roles import Roles
from iPhoto.gui.ui.widgets.asset_grid import AssetGrid


class Scheduler(QObject):
    ready = Signal(object, object)
    source_resolved = Signal(object, object)
    verified = Signal(object, object)
    failed = Signal(object, object)

    def __init__(self):
        super().__init__()
        self.requests = []
        self.verify = Mock()

    def request(self, *args, **kwargs):
        self.requests.append(args)

    def promote(self, token):
        pass

    def cancel(self):
        pass

    def shutdown(self):
        pass


class Window(QObject):
    previewClosed = Signal(int)
    mediaPresented = Signal(int)
    previewUnavailable = Signal(str)
    playbackUnavailable = Signal(int)
    previewSourceLoaded = Signal(int)

    def __init__(self):
        super().__init__()
        self.shutdown_threaded_playback = Mock()
        self.show_placeholder = Mock()
        self.show_prepared = Mock()
        self.prepare_preview = Mock()
        self.activate_preview = Mock()
        self.close_preview = Mock()
        self.show_unavailable = Mock()
        self.open_preview_source = Mock(return_value=True)
        self.take_loading_player = Mock(return_value=None)
        self.resume_verified_retry = Mock(return_value=False)


def setup_preview(qapp, tmp_path):
    del qapp
    request = VideoPreparationRequest("a", tmp_path / "a.mov", tmp_path / "a.mov")
    model = QStandardItemModel()
    model.appendRow(QStandardItem("video"))
    model.preview_descriptor = lambda _: request
    view = Mock()
    view.visualRect.return_value = QRect(1, 2, 100, 80)
    view.viewport.return_value.mapToGlobal.side_effect = lambda p: QPoint(p)
    scheduler, window = Scheduler(), Window()
    session = SimpleNamespace(media_preparation=object(), foreground_activity=ForegroundActivity())
    binding = [session, 1]
    controller = PreviewController(
        window,
        session_getter=lambda: binding[0],
        library_epoch_getter=lambda: binding[1],
        scheduler=scheduler,
    )
    prepared = PreparedVideo(
        "a",
        request.media_path,
        request.adjustment_path,
        42,
        99,
        VideoMetadata(90, 1920, 1080, False, 2),
        {"Crop_Rotate90": 1},
        (100, 900),
        False,
        True,
    )
    return controller, scheduler, window, session, model, view, prepared, binding


def test_press_prepares_but_never_constructs_window_or_player(qapp, tmp_path):
    c, s, w, session, m, v, p, b = setup_preview(qapp, tmp_path)
    c._prepare_press(v, m.index(0, 0))
    assert len(s.requests) == 1
    w.show_placeholder.assert_not_called()
    w.prepare_preview.assert_not_called()
    assert not session.foreground_activity.active
    s.ready.emit(c._token, p)
    w.prepare_preview.assert_called_once()
    w.activate_preview.assert_not_called()
    c._handle_request_preview(v, m.index(0, 0))
    w.prepare_preview.assert_called_once()
    value, tx = w.prepare_preview.call_args.args
    assert value is p
    assert tx.source_identity.source_mtime_ns == 99
    assert tx.source_identity.path == p.media_path
    assert c.transactions.snapshot.transaction == tx
    assert session.foreground_activity.active


@pytest.mark.parametrize("loaded_first", [False, True])
def test_early_source_waits_for_loaded_metadata_and_post_open_verification(qapp, tmp_path, loaded_first):
    controller, scheduler, window, session, model, view, prepared, _ = setup_preview(qapp, tmp_path)
    index = model.index(0, 0)
    controller._prepare_press(view, index)
    token = controller._token
    prepared = replace(prepared, source_revision=FileRevision(42, 99, 100, 1, 2))
    source = ResolvedVideoSource("a", prepared.media_path, prepared.adjustment_path, prepared.source_revision)
    scheduler.source_resolved.emit(token, source)
    window.open_preview_source.assert_called_once_with(source, token.request_generation)
    assert not session.foreground_activity.active
    loaded = lambda: window.previewSourceLoaded.emit(token.request_generation)
    ready = lambda: scheduler.ready.emit(token, prepared)
    first, second = (loaded, ready) if loaded_first else (ready, loaded)
    first()
    scheduler.verify.assert_not_called()
    controller._handle_request_preview(view, index)
    second()
    scheduler.verify.assert_called_once()
    window.prepare_preview.assert_not_called()
    scheduler.verified.emit(token, prepared)
    window.prepare_preview.assert_called_once()
    window.open_preview_source.assert_called_once()


def test_cancelled_early_source_cannot_request_verification_or_present(qapp, tmp_path):
    controller, scheduler, window, _, model, view, prepared, _ = setup_preview(qapp, tmp_path)
    controller._prepare_press(view, model.index(0, 0))
    token = controller._token
    prepared = replace(prepared, source_revision=FileRevision(42, 99, 100, 1, 2))
    source = ResolvedVideoSource("a", prepared.media_path, prepared.adjustment_path, prepared.source_revision)
    scheduler.source_resolved.emit(token, source)
    scheduler.ready.emit(token, prepared)
    controller.cancel_preview()
    window.previewSourceLoaded.emit(token.request_generation)
    scheduler.verified.emit(token, prepared)
    scheduler.verify.assert_not_called()
    window.prepare_preview.assert_not_called()


def test_trigger_before_preparation_keeps_placeholder_and_commits_only_current(qapp, tmp_path):
    c, s, w, session, m, v, p, b = setup_preview(qapp, tmp_path)
    c._prepare_press(v, m.index(0, 0))
    token = c._token
    c._handle_request_preview(v, m.index(0, 0))
    w.show_placeholder.assert_called_once()
    w.prepare_preview.assert_not_called()
    s.ready.emit(token, p)
    w.prepare_preview.assert_called_once()
    w.mediaPresented.emit(token.request_generation)
    assert c.transactions.snapshot.state is DetailRenderState.PRESENTED


@pytest.mark.parametrize(
    ("is_live", "width", "rotation", "aspect"),
    [
        (False, 3840, 0, 16 / 9),
        (False, 3840, 90, 9 / 16),
        (False, 0, 0, None),
        (False, 3840, None, None),
        (True, 3840, 0, None),
    ],
)
def test_trigger_uses_indexed_video_aspect_while_preparation_is_pending(
    qapp, tmp_path, is_live, width, rotation, aspect
):
    controller, _, window, _, model, view, _, _ = setup_preview(qapp, tmp_path)
    request = replace(
        model.preview_descriptor(0),
        is_live=is_live,
        info={"w": width, "h": 2160, "video_rotation_cw": rotation},
    )
    model.preview_descriptor = lambda _: request

    index = model.index(0, 0)
    controller._prepare_press(view, index)
    controller._handle_request_preview(view, index)

    window.prepare_preview.assert_not_called()
    assert window.show_placeholder.call_args.kwargs["aspect_ratio_hint"] == aspect


def test_release_cancels_pending_delivery_but_retains_activity_until_delayed_close(qapp, tmp_path):
    c, s, w, session, m, v, p, b = setup_preview(qapp, tmp_path)
    c._prepare_press(v, m.index(0, 0))
    token = c._token
    c._handle_request_preview(v, m.index(0, 0))
    c.close_preview_after_release()
    s.ready.emit(token, p)
    w.prepare_preview.assert_not_called()
    assert session.foreground_activity.active
    w.previewClosed.emit(token.request_generation)
    assert not session.foreground_activity.active


@pytest.mark.parametrize("other", [Qt.RightButton, Qt.MiddleButton])
def test_other_button_release_does_not_strand_foreground_lease(qapp, tmp_path, qtbot, other):
    c, s, w, session, model, _, prepared, _ = setup_preview(qapp, tmp_path)
    grid = AssetGrid()
    qtbot.addWidget(grid)
    grid.setModel(model)
    c.bind_view(grid)
    point = grid.visualRect(model.index(0, 0)).center()
    QTest.mousePress(grid.viewport(), Qt.LeftButton, pos=point)
    token = c._token
    s.ready.emit(token, prepared)
    grid._on_long_press_timeout()
    w.mediaPresented.emit(token.request_generation)
    assert session.foreground_activity.active
    QTest.mouseClick(grid.viewport(), other, pos=point)
    assert grid._long_press_active and c._is_current(token)
    w.close_preview.assert_not_called()
    QTest.mouseRelease(grid.viewport(), Qt.LeftButton, pos=point)
    w.close_preview.assert_called_once_with(True)
    w.previewClosed.emit(token.request_generation)
    assert not session.foreground_activity.active and c._token is None
    c.shutdown()


def test_old_library_result_and_old_close_cannot_affect_next_request(qapp, tmp_path):
    c, s, w, session, m, v, p, b = setup_preview(qapp, tmp_path)
    c._prepare_press(v, m.index(0, 0))
    old = c._token
    b[1] += 1
    c.cancel_preview()
    c._prepare_press(v, m.index(0, 0))
    new = c._token
    c._handle_request_preview(v, m.index(0, 0))
    s.ready.emit(old, p)
    w.previewClosed.emit(old.request_generation)
    assert session.foreground_activity.active
    w.prepare_preview.assert_not_called()
    s.ready.emit(new, p)
    w.prepare_preview.assert_called_once()


def test_preparation_error_keeps_thumbnail_releases_activity_and_is_terminal(qapp, tmp_path):
    c, s, w, session, m, v, p, b = setup_preview(qapp, tmp_path)
    c._prepare_press(v, m.index(0, 0))
    s.failed.emit(c._token, OSError("broken"))
    c._handle_request_preview(v, m.index(0, 0))
    w.show_unavailable.assert_called_once()
    assert not session.foreground_activity.active
    assert c.transactions.snapshot.state is DetailRenderState.FAILED


def test_descriptor_does_not_read_live_motion_role_or_filesystem(qapp, tmp_path, monkeypatch):
    model = QStandardItemModel()
    item = QStandardItem("live")
    model.appendRow(item)
    item.setData(True, Roles.IS_LIVE)
    item.setData(str(tmp_path / "a.heic"), Roles.ABS)
    original = model.data

    def data(index, role):
        assert role not in (Roles.LIVE_MOTION_ABS, Roles.LIVE_MOTION_REL, Roles.SIZE)
        return original(index, role)

    model.data = data
    monkeypatch.setattr(
        Path, "stat", lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("GUI stat"))
    )
    result = PreviewController._descriptor(model.index(0, 0))
    assert result.is_live and result.media_path is None


def test_speculative_media_cancel_is_immediate_and_has_no_foreground_lease(qapp, tmp_path):
    c, s, w, session, m, v, p, b = setup_preview(qapp, tmp_path)
    c._prepare_press(v, m.index(0, 0))
    token = c._token
    s.ready.emit(token, p)
    w.prepare_preview.assert_called_once()
    assert not session.foreground_activity.active
    c._cancel_preparation()
    w.close_preview.assert_called_with(False)
    s.ready.emit(token, p)
    assert w.prepare_preview.call_count == 1
    assert c._token is None
    assert c.transactions.snapshot.state is DetailRenderState.CANCELLED


@pytest.mark.parametrize("finish", ["loaded", "failed", "mutation", "shutdown"])
def test_short_click_retires_one_pending_loader_without_waiting(qapp, tmp_path, qtbot, finish):
    class Loader(QObject):
        mediaStatusChanged = Signal(object)
        errorOccurred = Signal(object, str)

    c, s, w, session, model, _, prepared, _ = setup_preview(qapp, tmp_path)
    grid = AssetGrid()
    qtbot.addWidget(grid)
    grid.setModel(model)
    c.bind_view(grid)
    index = model.index(0, 0)
    loader = Loader()
    loader.setSource = Mock()
    w.take_loading_player.return_value = loader
    grid.previewProbeRequested.emit(index)
    s.ready.emit(c._token, prepared)
    grid.previewClickPending.emit(index)
    grid.previewPreparationCancelled.emit()
    c.cancel_preview()  # The click handler and Gallery hide also cancel.
    loader.setSource.assert_not_called()
    assert c._token is None and not session.foreground_activity.active

    grid.previewProbeRequested.emit(index)
    s.source_resolved.emit(c._token, ResolvedVideoSource(
        "a", prepared.media_path, prepared.adjustment_path, FileRevision(42, 99, 100, 1, 2),
    ))
    s.ready.emit(c._token, prepared)
    w.open_preview_source.assert_not_called()
    assert w.prepare_preview.call_count == 1
    grid.requestPreview.emit(index)
    assert w.prepare_preview.call_count == 2
    if finish == "loaded":
        loader.mediaStatusChanged.emit(object())
    elif finish == "failed":
        loader.errorOccurred.emit(object(), "cancelled loader")
    elif finish == "mutation":
        c.drain_retired_player()
    else:
        c.shutdown()
    qapp.processEvents()
    loader.setSource.assert_called_once()
    assert loader.setSource.call_args.args[0].isEmpty()
    assert c._retiring_player is None
    if finish != "shutdown":
        assert session.foreground_activity.active
        c.shutdown()


def test_metadata_ready_and_trigger_promote_one_media_request(qapp, tmp_path):
    c, s, w, session, m, v, p, b = setup_preview(qapp, tmp_path)
    c._prepare_press(v, m.index(0, 0))
    s.ready.emit(c._token, p)
    c._handle_request_preview(v, m.index(0, 0))
    c._handle_request_preview(v, m.index(0, 0))
    w.prepare_preview.assert_called_once()
    w.activate_preview.assert_called_once_with(c._generation)
    assert session.foreground_activity.active
    c.shutdown()
    assert not session.foreground_activity.active


def test_changed_cached_source_revision_rejects_prepared_media(qapp, tmp_path):
    c, s, w, session, m, v, p, b = setup_preview(qapp, tmp_path)
    c._prepare_press(v, m.index(0, 0))
    token = c._token
    request = c._request
    m.preview_descriptor = lambda _: replace(request, info={"index_revision": 2})
    s.ready.emit(token, p)
    w.prepare_preview.assert_not_called()
    c.shutdown()


@pytest.mark.parametrize("notify", [True, False])
def test_changed_row_cannot_rearm_or_click_before_confirmation(qapp, tmp_path, qtbot, notify):
    c, s, w, session, model, _, prepared, _ = setup_preview(qapp, tmp_path)
    grid = AssetGrid()
    qtbot.addWidget(grid)
    grid.setModel(model)
    c.bind_view(grid)
    clicked = Mock()
    grid.itemClicked.connect(clicked)
    index = model.index(0, 0)
    point = grid.visualRect(index).center()
    QTest.mousePress(grid.viewport(), Qt.LeftButton, pos=point)
    original = c._token
    assert original is not None and grid._press_timer.isActive()
    model.preview_descriptor = lambda _: VideoPreparationRequest("b", tmp_path / "b.mov", tmp_path / "b.mov")
    if notify:
        model.dataChanged.emit(index, index, [])
        assert not grid._press_timer.isActive()
    grid.requestPreview.emit(index)  # Also simulate an already queued timeout.
    s.ready.emit(original, prepared)
    QTest.mouseRelease(grid.viewport(), Qt.LeftButton, pos=point)
    assert len(s.requests) == 1 and c._token is None
    assert not session.foreground_activity.active
    w.activate_preview.assert_not_called()
    clicked.assert_not_called()
    c.shutdown()


def test_active_source_revision_change_releases_only_its_current_lease(qapp, tmp_path):
    c, s, w, session, m, v, p, b = setup_preview(qapp, tmp_path)
    c._prepare_press(v, m.index(0, 0))
    s.ready.emit(c._token, p)
    c._handle_request_preview(v, m.index(0, 0))
    request = c._request
    m.preview_descriptor = lambda _: replace(request, info={"index_revision": 2})
    m.dataChanged.emit(m.index(0, 0), m.index(0, 0), [])
    assert c._token is None and not session.foreground_activity.active
    w.close_preview.assert_called_with(False)
    c.shutdown()
    qapp.processEvents()


@pytest.mark.parametrize("via_layout", [False, True])
def test_invalidated_pressed_row_retires_confirmed_preview(qapp, tmp_path, via_layout):
    c, s, w, session, m, v, p, _binding = setup_preview(qapp, tmp_path)
    index = m.index(0, 0)
    c._prepare_press(v, index)
    token = c._token
    s.ready.emit(token, p)
    c._handle_request_preview(v, index)
    assert session.foreground_activity.active
    w.close_preview.reset_mock()

    if via_layout:
        m.layoutAboutToBeChanged.emit()
        m.changePersistentIndex(index, QModelIndex())
        m.layoutChanged.emit()
    else:
        assert m.removeRow(index.row())

    w.close_preview.assert_called_once_with(False)
    assert c._token is None
    assert not session.foreground_activity.active
    w.mediaPresented.emit(token.request_generation)
    assert c.transactions.snapshot.state is DetailRenderState.CANCELLED


def test_unrelated_row_removal_preserves_held_preview(qapp, tmp_path):
    c, s, w, session, m, v, p, _binding = setup_preview(qapp, tmp_path)
    m.insertRow(0, QStandardItem("other"))
    index = m.index(1, 0)
    c._prepare_press(v, index)
    token = c._token
    s.ready.emit(token, p)
    c._handle_request_preview(v, index)
    assert m.removeRow(0)

    assert c._token == token
    assert session.foreground_activity.active
    w.mediaPresented.emit(token.request_generation)
    assert c.transactions.snapshot.state is DetailRenderState.PRESENTED
    c.shutdown()


def test_preview_can_use_the_visible_cached_micro_thumbnail(qapp):
    from PySide6.QtGui import QImage
    model = QStandardItemModel()
    model.appendRow(QStandardItem("video"))
    image = QImage(16, 12, QImage.Format.Format_RGB32)
    image.fill(0)
    model.full_thumbnail = lambda *_: None
    model.tile_snapshot = lambda *_: SimpleNamespace(full_pixmap=None, micro_image=image)
    thumbnail = PreviewController._cached_thumbnail(model.index(0, 0))
    assert thumbnail.size() == image.size()
