"""Manual face submissions preserve the selected media and its live widgets."""

from dataclasses import replace
from pathlib import Path
from threading import Thread
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from PySide6.QtCore import QCoreApplication, QEvent, QObject, QPointF, QRectF, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QWidget

from iPhoto.domain.models.query import AssetQuery
from iPhoto.gui.coordinators import playback_coordinator as playback_module
from iPhoto.gui.coordinators.playback_coordinator import PlaybackCoordinator
from iPhoto.gui.ui.media import MediaSelectionSession, MediaSelectionState
from iPhoto.gui.ui.tasks.manual_face_add_worker import ManualFaceAddWorker
from iPhoto.gui.ui.widgets.face_name_overlay import FaceNameOverlayWidget
from iPhoto.gui.ui.widgets.info_panel import InfoPanel
from iPhoto.gui.viewmodels.asset_dto_converter import scan_row_to_dto
from iPhoto.gui.viewmodels.detail_viewmodel import DetailViewModel
from iPhoto.gui.viewmodels.gallery_collection_store import GalleryCollectionStore
from iPhoto.gui.viewmodels.gallery_viewmodel import GalleryViewModel
from iPhoto.gui.viewmodels.gallery_window_loader import GallerySelectionAnchorResult, GalleryWindowResult
from iPhoto.gui.viewmodels.signal import Signal
from iPhoto.people.index_coordinator import PeopleSnapshotEvent
from iPhoto.people.manual_faces import ManualFaceValidationError
from iPhoto.people.records import AssetFaceAnnotation
from iPhoto.people.service import ManualFaceAddResult


class _Viewer(QWidget):
    def has_image_content(self):
        return True

    def image_rect_to_viewport(self, x, y, width, height, **_kwargs):
        return QRectF(x, y, width, height)

    def viewport_to_image(self, point):
        return QPointF(point)


class _People:
    def __init__(self, root):
        self.root = root
        self.ids = [f"asset-{index}" for index in range(1000)]
        self.faces = [AssetFaceAnnotation(
            "existing", "person-a", "Existing", 30, 30, 80, 80, 420, 320,
        )]
        self.on_saved = lambda: None
        self.fail = False
        self.calls = 0

    def library_root(self):
        return self.root

    def list_asset_face_annotations(self, asset_id):
        return list(self.faces) if asset_id == "asset-700" else []

    def list_clusters(self, **_kwargs):
        summaries = {}
        for face in self.faces:
            if face.person_id not in summaries:
                summaries[face.person_id] = SimpleNamespace(
                    person_id=face.person_id, name=face.display_name,
                    thumbnail_path=None, face_count=0,
                )
            summaries[face.person_id].face_count += 1
        return list(summaries.values())

    def build_cluster_query(self, _person_id):
        return AssetQuery(asset_ids=list(self.ids))

    def add_manual_face(self, *, asset_id, requested_box, name_or_none, person_id):
        self.calls += 1
        if self.fail:
            raise ManualFaceValidationError("The selected photo file could not be found.")
        face_id = f"manual-{self.calls}"
        self.faces.append(AssetFaceAnnotation(
            face_id, person_id or "person-new", name_or_none, *requested_box,
            420, 320, is_manual=True,
        ))
        self.on_saved()
        return ManualFaceAddResult(asset_id, face_id, person_id or "person-new", person_id is None)


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


@pytest.fixture()
def view_state(tmp_path, monkeypatch, qapp):
    app = qapp
    root = tmp_path / "Library"
    root.mkdir()
    people = _People(root)
    requests = []
    store = GalleryCollectionStore(SimpleNamespace(library_root=root), library_root=root)
    store.set_window_request_handler(requests.append)
    gallery = GalleryViewModel(
        store=store,
        context=SimpleNamespace(
            library=SimpleNamespace(root=lambda: root, people_service=people),
            library_session=None,
        ),
        facade=Mock(),
        asset_state_service=None,
        location_trash_service=SimpleNamespace(locationAssetsLoaded=Signal(), errorRaised=Signal()),
    )
    gallery.open_people_cluster_gallery(people.build_cluster_query("person-a"), kind="person", entity_id="person-a")
    first = scan_row_to_dto(root, "first.jpg", {"id": "asset-0", "rel": "first.jpg", "media_type": 0})
    current = scan_row_to_dto(root, "current.jpg", {
        "id": "asset-700", "rel": "current.jpg", "media_type": 0, "w": 420, "h": 320,
    })
    initial = requests[-1]
    assert store.apply_window_result(GalleryWindowResult(
        generation=initial.generation, first=0, last=79, rows={0: first, 700: current},
        total_count=1000, collection_revision=42, requested_revision=initial.collection_revision,
    ))
    selection = MediaSelectionSession()
    selection.bind_collection(store)
    detail = DetailViewModel(collection_store=store, media_session=selection, asset_state_service=None)
    detail.show_row(700)

    surface = QWidget()
    surface.resize(420, 320)
    viewer = _Viewer(surface)
    viewer.resize(surface.size())
    overlay = FaceNameOverlayWidget(surface)
    overlay.setGeometry(surface.rect())
    overlay.set_viewer(viewer)
    panel = InfoPanel(surface)
    panel.set_asset_metadata({**detail.presentation.value.info, "lens": "Lens specification " * 160})
    surface.show()
    panel.show()
    app.processEvents()
    panel.move(123, 145)
    panel._body_scroll.verticalScrollBar().setValue(30)

    playback = PlaybackCoordinator.__new__(PlaybackCoordinator)
    QObject.__init__(playback)
    playback._library_epoch = 0
    playback._people_service = people
    playback._people_library_root = root
    playback._pet_service = None
    playback._face_name_overlay = overlay
    playback._info_panel = panel
    playback._current_presentation = detail.presentation.value
    playback._detail_vm = detail
    playback._detail_request_generation = detail.presentation.value.request_generation
    playback._detail_render_transaction = object()
    playback._active_async_token = object()
    playback._detail_render_coordinator = Mock(snapshot=None, begin=Mock(return_value=False))
    playback._player_view = SimpleNamespace(
        still_edit_active=False,
        video_area=SimpleNamespace(is_edit_mode_active=lambda: False),
        show_placeholder=Mock(), load_image=Mock(),
    )
    playback._router = Mock(is_detail_view_active=Mock(return_value=True))
    playback._asset_model = Mock(set_current_asset=Mock(side_effect=lambda row, _path: row))
    playback._update_header = Mock()
    playback._reconcile_action_capabilities = Mock()
    playback._update_favorite_icon = Mock()
    playback._select_filmstrip_row = Mock()
    playback._clear_play_profile = Mock()
    playback._show_face_names = False
    playback._overlay_request_generation = 0
    playback._overlay_pool = Mock()
    playback._presented_still_source = current.abs_path
    playback._presented_still_generation = detail.presentation.value.request_generation
    playback._schedule_recognition_overlay = Mock()
    playback._recognition_query_service = SimpleNamespace(library_root=root, invalidate=Mock())
    playback._manual_face_worker_factory = ManualFaceAddWorker
    playback._people_dashboard_refresh_callback = Mock()
    playback._pending_manual_face_sequence = 0
    playback._manual_face_requests = {}
    playback._reset_manual_face_state()
    detail.presentation_changed.connect(playback._handle_presentation_changed)
    overlay.manualFaceSubmitted.connect(playback._handle_manual_face_submitted)
    playback._refresh_info_panel_faces(current.id)
    workers = []
    monkeypatch.setattr(playback_module, "QThreadPool", SimpleNamespace(
        globalInstance=lambda: SimpleNamespace(start=lambda worker, _priority: workers.append(worker)),
    ))
    requests.clear()
    yield SimpleNamespace(
        app=app, root=root, people=people, store=store, gallery=gallery, selection=selection,
        detail=detail, playback=playback, overlay=overlay, panel=panel, surface=surface,
        workers=workers, requests=requests, current=current, first=first,
    )
    panel.shutdown()
    panel.close()
    overlay.clear_annotations()
    surface.close()
    panel.deleteLater()
    surface.deleteLater()
    playback.deleteLater()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    app.processEvents()


def _submit(state, name="Alice"):
    state.playback._handle_manual_face_add_requested()
    editor = state.overlay._manual_editor
    editor.setText(name)
    QTest.keyClick(editor, Qt.Key.Key_Return)
    assert len(state.workers) >= 1
    return state.workers[-1]


def _snapshot(state):
    event = PeopleSnapshotEvent(
        library_root=state.root, revision=1, event_id="manual-face-committed",
        changed_asset_ids=(state.current.id,), changed_person_ids=("person-a",),
    )
    state.gallery.handle_people_snapshot_committed(event)
    state.playback.handle_people_snapshot_committed(event)
    # The desktop's sidebar/Detail wiring can deliver the same event twice.
    state.playback.handle_people_snapshot_committed(event)


@pytest.mark.parametrize("snapshot_first", [False, True])
@pytest.mark.parametrize("name", ["Alice", "Existing"])
def test_return_promotes_one_face_without_reloading_media(view_state, snapshot_first, name):
    state = view_state
    presentation = state.playback._current_presentation
    transaction = state.playback._detail_render_transaction
    token = state.playback._active_async_token
    existing_avatar = state.panel._face_avatar_widgets()[0]
    worker = _submit(state, name)
    pending_avatar = state.panel._face_avatar_widgets()[1]
    existing_overlay_state = state.overlay._states["person:existing"]
    geometry = state.panel.geometry()
    scroll = state.panel._body_scroll.verticalScrollBar().value()
    assert scroll > 0

    def notify():
        _snapshot(state)
        state.playback._refresh_info_panel_faces(state.current.id)
        assert len(state.panel._asset_faces) == 2

    if snapshot_first:
        state.people.on_saved = notify
    worker.run()
    if not snapshot_first:
        notify()
    state.app.processEvents()

    assert state.selection.current_row() == 700
    assert state.selection.current_source() == state.current.abs_path
    assert state.playback._current_presentation is presentation
    assert state.playback._detail_render_transaction is transaction
    assert state.playback._active_async_token is token
    assert state.requests == []
    assert state.panel._face_avatar_widgets() == [existing_avatar, pending_avatar]
    assert pending_avatar._annotation.face_id == "person:manual-1"
    assert pending_avatar.isEnabled()
    assert state.panel.geometry() == geometry
    assert state.panel._body_scroll.verticalScrollBar().value() == scroll
    assert state.overlay._states["person:existing"] is existing_overlay_state
    assert state.overlay._states["person:manual-1"].layout.label_text == name
    assert state.overlay._recent_manual_face_id == "person:manual-1"
    assert state.overlay._manual_draft is None
    assert state.overlay.isVisible()
    assert state.playback._show_face_names is False
    assert not state.playback._manual_face_add_inflight
    state.playback._player_view.show_placeholder.assert_not_called()
    state.playback._player_view.load_image.assert_not_called()
    state.playback._detail_render_coordinator.begin.assert_not_called()


@pytest.mark.parametrize("snapshot_first", [False, True])
def test_saved_manual_identity_is_available_for_inline_reassignment(view_state, snapshot_first):
    state = view_state
    worker = _submit(state, "Alice")
    if snapshot_first:
        state.people.on_saved = lambda: _snapshot(state)
    worker.run()
    if not snapshot_first:
        _snapshot(state)
    state.app.processEvents()

    state.overlay._start_editing("person:existing")
    editor = state.overlay._editor
    assert editor is not None
    matches = editor._model.match(
        editor._model.index(0, 0), Qt.ItemDataRole.UserRole,
        "person:person-new", 1, Qt.MatchFlag.MatchExactly,
    )
    assert len(matches) == 1
    assert matches[0].data() == "Alice"
    reassignments = []
    renames = []
    state.overlay.annotationReassignmentSubmitted.connect(reassignments.append)
    state.overlay.renameSubmitted.connect(renames.append)
    editor._handle_completion_activated(matches[0])
    QTest.keyClick(editor, Qt.Key.Key_Return)
    state.app.processEvents()

    assert len(reassignments) == 1
    assert reassignments[0].context.asset_id == state.current.id
    assert reassignments[0].context.annotation_id == "existing"
    assert reassignments[0].target.key == "person:person-new"
    assert renames == []
    assert state.requests == []


def test_membership_refresh_retains_deep_media_through_async_window(view_state):
    state = view_state
    render_key = state.detail.presentation.value.render_key
    generation = state.detail.presentation.value.request_generation
    state.people.ids.append("new-asset")
    paths = []
    state.selection.selectionChanged.connect(lambda snapshot, _reason: paths.append(snapshot.path))

    _snapshot(state)

    assert state.selection.selection_state() is MediaSelectionState.ANCHOR_RESOLVING
    assert state.selection.current_source() == state.current.abs_path
    request = state.requests[-1]
    assert request.selection_anchor.path == state.current.abs_path
    assert state.store.apply_window_result(GalleryWindowResult(
        generation=request.generation, first=0, last=79, rows={0: state.first},
        total_count=1001, collection_revision=42, requested_revision=request.collection_revision,
        selection_anchor_result=GallerySelectionAnchorResult(
            anchor=request.selection_anchor, status="resolved", row=701, dto=state.current,
        ),
    ))

    assert state.selection.current_row() == 701
    assert all(path == state.current.abs_path for path in paths)
    assert state.detail.presentation.value.render_key == render_key
    assert state.detail.presentation.value.request_generation == generation
    state.playback._player_view.show_placeholder.assert_not_called()
    state.playback._player_view.load_image.assert_not_called()


def test_repeated_return_is_one_submission_and_failure_retains_the_draft(view_state):
    state = view_state
    existing_avatar = state.panel._face_avatar_widgets()[0]
    state.people.fail = True
    worker = _submit(state)
    editor = state.overlay._manual_editor
    state.overlay._submit_manual_face()
    state.playback._handle_manual_face_add_requested()
    assert state.workers == [worker]

    worker.run()

    assert state.panel._face_avatar_widgets() == [existing_avatar]
    assert state.overlay._manual_editor is editor
    assert editor.isEnabled()
    assert editor.text() == "Alice"
    assert state.selection.current_row() == 700
    assert state.playback._pending_manual_face_annotations == {}
    assert not state.playback._manual_face_add_inflight


@pytest.mark.parametrize("failure", [False, True])
def test_late_worker_result_does_not_change_the_new_media(view_state, failure):
    state = view_state
    worker = _submit(state)
    state.people.fail = failure
    state.detail.show_row(0)
    assert state.playback._manual_face_overlay_target is None
    assert not state.playback._should_show_face_name_overlay(state.detail.presentation.value)
    state.overlay.clear_annotations()
    state.panel.set_asset_faces([])
    overlay_generation = state.playback._overlay_request_generation

    worker.run()

    assert state.selection.current_source() == state.first.abs_path
    assert state.playback._current_presentation.path == state.first.abs_path
    assert state.overlay._states == {}
    assert state.panel._asset_faces == []
    assert state.playback._overlay_request_generation == overlay_generation
    assert not state.playback._manual_face_add_inflight


def test_old_library_callbacks_cannot_complete_a_new_request(view_state):
    state = view_state
    old_worker = _submit(state)
    state.playback._reset_manual_face_state()
    state.playback._library_epoch += 1
    new_worker = _submit(state, "New name")

    old_worker.signals.ready.emit(ManualFaceAddResult(state.current.id, "old", "old-person", True))
    old_worker.signals.error.emit("An old library error")
    old_worker.signals.finished.emit()

    assert state.playback._manual_face_add_inflight
    assert state.overlay._manual_editor.text() == "New name"
    assert len(state.panel._asset_faces) == 2
    assert not state.panel._face_avatar_widgets()[1].isEnabled()
    new_worker.run()
    assert not state.playback._manual_face_add_inflight
    assert state.overlay._states["person:manual-1"].layout.label_text == "New name"
    assert state.playback._manual_face_requests == {}


def test_background_worker_callbacks_are_delivered_to_the_current_gui_request(view_state):
    state = view_state
    worker = _submit(state)
    thread = Thread(target=worker.run)
    thread.start()
    thread.join(timeout=2)
    assert not thread.is_alive()
    state.app.processEvents()

    assert not state.playback._manual_face_add_inflight
    assert state.overlay._recent_manual_face_id == "person:manual-1"
    assert len(state.panel._asset_faces) == 2
