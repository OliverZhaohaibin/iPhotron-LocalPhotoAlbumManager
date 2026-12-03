from __future__ import annotations

from contextlib import closing, contextmanager
from pathlib import Path
import threading
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock

import numpy as np
import pytest
from PIL import Image

from iPhoto.bootstrap.library_session import LibrarySession, create_headless_library_session
from iPhoto.cache.index_store import get_global_repository
from iPhoto.domain.models.query import AssetQuery
from iPhoto.domain.recognition_availability import IdentityAvailability
from iPhoto.gui.coordinators.navigation_coordinator import NavigationCoordinator
from iPhoto.gui.services.pinned_items_service import PinnedItemsService, PinnedSidebarItem
from iPhoto.gui.ui.widgets.people_dashboard_dialogs import MergeConfirmDialog
from iPhoto.people.pipeline import DetectedAssetFaces, build_person_records_from_faces
from iPhoto.people.records import FaceRecord
from iPhoto.pets.pipeline import DetectedAssetPets, build_pet_records_from_detections
from iPhoto.pets.records import PetDetectionRecord
from iPhoto.recognition.restore_snapshot import ProjectionNotReadyError
from iPhoto.settings.manager import SettingsManager


@pytest.fixture
def navigation(tmp_path, monkeypatch, qapp):
    queries = SimpleNamespace(revision=1, validate_identity_availability=Mock())
    context = SimpleNamespace(
        library=SimpleNamespace(root=lambda: tmp_path),
        library_session=SimpleNamespace(library_root=tmp_path, recognition_queries=queries),
    )
    gallery = MagicMock()
    pins = MagicMock()
    coordinator = NavigationCoordinator(
        sidebar=MagicMock(),
        router=MagicMock(),
        gallery_vm=gallery,
        context=context,
        facade=MagicMock(),
        pinned_items_service=pins,
    )
    jobs = []
    monkeypatch.setattr(coordinator._pin_check_pool, "start", jobs.append)
    monkeypatch.setattr(coordinator._identity_refresh_pool, "start", jobs.append)
    warning = Mock()
    monkeypatch.setattr(
        "iPhoto.gui.coordinators.navigation_coordinator.dialogs.show_warning", warning
    )
    yield coordinator, queries, gallery, pins, jobs, warning, context
    coordinator.shutdown()
    coordinator._pin_check_pool.waitForDone(1000)
    coordinator._identity_refresh_pool.waitForDone(1000)


def result(root, state, *, ids=(), revision=1):
    return IdentityAvailability(root, "person:A", state, ids, 1, revision)


def test_keep_empty_pin_opens_empty_gallery_and_prompts_on_every_click(
    navigation, tmp_path, monkeypatch
):
    coordinator, queries, gallery, pins, jobs, warning, _ = navigation
    queries.validate_identity_availability.return_value = result(tmp_path, "empty")
    confirm = Mock(return_value=False)
    monkeypatch.setattr(MergeConfirmDialog, "confirm_action", confirm)
    item = PinnedSidebarItem("person", "A", "Alice")

    for _ in range(2):
        coordinator.open_pinned_item(item)
        assert jobs
        jobs.pop(0).run()
        jobs.pop(0).run()

    assert confirm.call_count == 2
    assert confirm.call_args.kwargs["default_to_cancel"] is True
    gallery.open_pinned_people_query.assert_called_with(
        AssetQuery(asset_ids=[]), kind="person", entity_id="A"
    )
    pins.unpin.assert_not_called()
    pins.prune_missing_entity.assert_not_called()
    warning.assert_not_called()


@pytest.mark.parametrize("restored_during_dialog", [False, True])
def test_remove_pin_revalidates_after_confirmation(
    navigation, tmp_path, monkeypatch, restored_during_dialog
):
    coordinator, queries, gallery, pins, jobs, warning, _ = navigation
    queries.validate_identity_availability.side_effect = [
        result(tmp_path, "empty"),
        result(tmp_path, "available", ids=("restored",))
        if restored_during_dialog
        else result(tmp_path, "empty"),
    ]
    monkeypatch.setattr(MergeConfirmDialog, "confirm_action", Mock(return_value=True))
    coordinator.open_pinned_item(PinnedSidebarItem("person", "A", "Alice"))
    jobs.pop(0).run()
    pins.unpin.assert_not_called()
    jobs.pop(0).run()
    if restored_during_dialog:
        pins.unpin.assert_not_called()
        gallery.open_pinned_people_query.assert_called_once_with(
            AssetQuery(asset_ids=["restored"]), kind="person", entity_id="A"
        )
    else:
        pins.unpin.assert_called_once_with(kind="person", item_id="A", library_root=tmp_path)
        gallery.open_pinned_people_query.assert_not_called()
    warning.assert_not_called()


def test_unavailable_library_does_not_prompt_or_remove_pin(navigation, tmp_path, monkeypatch):
    coordinator, queries, gallery, pins, jobs, warning, _ = navigation
    queries.validate_identity_availability.return_value = result(tmp_path, "unknown")
    confirm = Mock()
    monkeypatch.setattr(MergeConfirmDialog, "confirm_action", confirm)
    coordinator.open_pinned_item(PinnedSidebarItem("pet", "P", "Miso"))
    jobs.pop(0).run()
    confirm.assert_not_called()
    gallery.open_pinned_people_query.assert_not_called()
    pins.unpin.assert_not_called()
    warning.assert_called_once()


def test_pin_check_rejects_replaced_library_session(navigation, tmp_path, monkeypatch):
    coordinator, queries, gallery, pins, jobs, warning, context = navigation
    queries.validate_identity_availability.return_value = result(tmp_path, "empty")
    confirm = Mock()
    monkeypatch.setattr(MergeConfirmDialog, "confirm_action", confirm)
    coordinator.open_pinned_item(PinnedSidebarItem("person", "A", "Alice"))
    context.library_session = SimpleNamespace(library_root=tmp_path, recognition_queries=object())
    jobs.pop(0).run()
    confirm.assert_not_called()
    pins.unpin.assert_not_called()
    gallery.open_pinned_people_query.assert_not_called()
    warning.assert_not_called()


def test_active_empty_pin_refreshes_without_prompt_when_media_returns(
    navigation, tmp_path, monkeypatch
):
    coordinator, queries, gallery, pins, jobs, warning, _ = navigation
    queries.validate_identity_availability.return_value = result(
        tmp_path, "available", ids=("restored",)
    )
    gallery.active_identity_selection.return_value = ("person", "A")
    confirm = Mock()
    monkeypatch.setattr(MergeConfirmDialog, "confirm_action", confirm)
    coordinator.refresh_active_identity(queries)
    jobs.pop(0).run()
    gallery.refresh_identity_selection.assert_called_once_with(AssetQuery(asset_ids=["restored"]))
    gallery.open_pinned_people_query.assert_not_called()
    confirm.assert_not_called()
    pins.unpin.assert_not_called()
    warning.assert_not_called()


@pytest.fixture
def pinned_library(tmp_path, qapp):
    root = tmp_path / "library"
    root.mkdir()
    photo = root / "photo.jpg"
    Image.new("RGB", (100, 100)).save(photo)
    get_global_repository(root).write_rows(
        [
            {"id": "asset", "rel": "photo.jpg", "media_type": 0},
        ]
    )
    session = create_headless_library_session(root)
    faces, detections = [], []
    for asset_id, person_id, pet_id in (("asset", "A", "P"), ("other", "Other", "OtherPet")):
        common = dict(
            asset_id=asset_id,
            asset_rel="photo.jpg" if asset_id == "asset" else "other.jpg",
            box_x=0,
            box_y=0,
            box_w=20,
            box_h=20,
            confidence=0.99,
            embedding=np.asarray([1.0, 0.0, 0.0], dtype=np.float32),
            embedding_dim=3,
            thumbnail_path=None,
            detected_at="2026-01-01T00:00:00+00:00",
            image_width=100,
            image_height=100,
        )
        faces.append(
            FaceRecord(
                face_id=f"F-{asset_id}", face_key=f"key:{asset_id}", person_id=person_id, **common
            )
        )
        detections.append(
            PetDetectionRecord(
                detection_id=f"D-{asset_id}",
                pet_key=f"v2:{asset_id}",
                pet_id=pet_id,
                embedding_model="fixture",
                detector_model="fixture",
                **common,
            )
        )
    face_repo = session.people.repository()
    pet_repo = session.pets.repository()
    face_repo.replace_all(faces, build_person_records_from_faces(faces))
    pet_repo.replace_all(detections, build_pet_records_from_detections(detections))
    assert session.people.rename_cluster("A", "Alice")
    assert session.pets.rename_pet("P", "Miso")
    group = session.people.create_group(["person:A", "pet:P"])
    assert group is not None
    settings = SettingsManager(path=tmp_path / "pins.json")
    settings.load()
    pins = PinnedItemsService(settings)
    pins.pin_person("A", "Alice", library_root=root)
    pins.pin_pet("P", "Miso", library_root=root)
    pins.pin_group(group.group_id, "Mixed", library_root=root)
    library = SimpleNamespace(
        root=root,
        photo=photo,
        session=session,
        pins=pins,
        ids={"person": "A", "pet": "P", "group": group.group_id},
    )
    yield library
    library.session.shutdown()


@contextmanager
def paused_projection(session):
    entered, release = threading.Event(), threading.Event()
    errors = []

    def hold():
        try:
            with session.recognition_mutations.restore_projection_scope():
                entered.set()
                assert release.wait(10)
        except Exception as exc:
            errors.append(exc)

    thread = threading.Thread(target=hold)
    thread.start()
    try:
        assert entered.wait(3)
        yield
    finally:
        release.set()
        thread.join(3)
    assert not thread.is_alive() and not errors


def bind_real_queries(navigation, library):
    coordinator, _, gallery, _, jobs, warning, context = navigation
    context.library.root = lambda: library.root
    context.library_session = library.session
    coordinator._pinned_items_service = library.pins
    return coordinator, library.session.recognition_queries, gallery, jobs, warning


@pytest.mark.parametrize("kind", ["person", "pet", "group"])
def test_cold_empty_pin_refreshes_from_background_asset_notification(
    navigation, pinned_library, monkeypatch, qapp, kind
):
    library = pinned_library
    assets = get_global_repository(library.root)
    assets.remove_rows([library.photo.name])
    library.photo.unlink()
    coordinator, queries, gallery, jobs, warning = bind_real_queries(navigation, library)
    confirm = Mock(return_value=False)
    monkeypatch.setattr(MergeConfirmDialog, "confirm_action", confirm)
    monkeypatch.setattr(
        "iPhoto.people.pipeline.FaceClusterPipeline.__init__",
        Mock(side_effect=AssertionError("pin refresh activated a model")),
    )
    monkeypatch.setattr(
        "iPhoto.pets.pipeline.PetClusterPipeline.__init__",
        Mock(side_effect=AssertionError("pin refresh activated a model")),
    )
    item = PinnedSidebarItem(kind, library.ids[kind], "Saved pin")
    gallery.active_identity_selection.return_value = (kind, item.item_id)

    coordinator.open_pinned_item(item)
    jobs.pop(0).run()
    jobs.pop(0).run()
    gallery.open_pinned_people_query.assert_called_once_with(
        AssetQuery(asset_ids=[]), kind=kind, entity_id=item.item_id
    )
    gallery.refresh_identity_selection.assert_not_called()

    Image.new("RGB", (100, 100)).save(library.photo)
    writer = threading.Thread(target=lambda: assets.append_rows([
        {"id": "asset", "rel": library.photo.name, "media_type": 0}
    ]))
    writer.start()
    writer.join(3)
    assert not writer.is_alive()
    qapp.processEvents()
    assert len(jobs) == 1
    jobs.pop(0).run()

    gallery.refresh_identity_selection.assert_called_once_with(AssetQuery(asset_ids=["asset"]))
    assert library.pins.is_pinned(kind=kind, item_id=item.item_id, library_root=library.root)
    confirm.assert_called_once()
    warning.assert_not_called()


@pytest.mark.parametrize("stop", ["unbind", "shutdown", "replace_session"])
def test_identity_notifications_reject_old_bindings(navigation, pinned_library, qapp, stop):
    coordinator, queries, gallery, jobs, _ = bind_real_queries(navigation, pinned_library)
    coordinator.bind_identity_queries(queries)
    coordinator.bind_identity_queries(queries)
    assert len(queries._asset_listeners) == 1
    gallery.active_identity_selection.return_value = ("person", "A")
    queries._on_assets_changed()

    if stop == "shutdown":
        coordinator.shutdown()
    elif stop == "unbind":
        coordinator.bind_identity_queries(None)
    else:
        navigation[-1].library_session = SimpleNamespace(
            library_root=pinned_library.root, recognition_queries=object()
        )
    qapp.processEvents()

    assert jobs == []
    gallery.refresh_identity_selection.assert_not_called()
    if stop != "replace_session":
        assert not queries._asset_listeners


def prepare_on_reader(session):
    errors = []

    def prepare():
        try:
            session.people.prepare_projection_read()
            session.pets.prepare_projection_read()
        except Exception as exc:
            errors.append(exc)

    thread = threading.Thread(target=prepare)
    thread.start()
    thread.join(5)
    assert not thread.is_alive() and not errors


@pytest.mark.parametrize("kind", ["person", "pet", "group"])
@pytest.mark.parametrize("saved", ["empty", "partial"])
def test_incomplete_legacy_snapshot_protects_pin_on_both_checks(
    pinned_library,
    navigation,
    monkeypatch,
    kind,
    saved,
):
    library = pinned_library
    # Keep the valid legacy native rows and human state; remove completeness
    # proof and the not-yet-backfilled observations for the pinned identities.
    for repository, facts, owners in (
        (library.session.people.repository(), "faces", "persons"),
        (library.session.pets.repository(), "pet_detections", "pets"),
    ):
        with closing(repository._connect()) as runtime, runtime:
            runtime.execute("DELETE FROM recognition_projection_meta")
        with closing(repository.state_repository._connect()) as state, state:
            where = "" if saved == "empty" else " WHERE asset_id = 'asset'"
            state.execute(f"DELETE FROM restore_{facts}{where}")
            if saved == "empty":
                state.execute(f"DELETE FROM restore_{owners}")
            state.execute("DELETE FROM recognition_restore_meta")
            state.execute("DELETE FROM recognition_restore_commits")
    # A cached empty group must not become an authority after replay either.
    library.session.people.repository().state_repository.replace_group_assets(
        library.ids["group"], []
    )
    library.session.shutdown()
    library.session = LibrarySession(library.root)
    coordinator, queries, gallery, jobs, warning = bind_real_queries(navigation, library)
    item = PinnedSidebarItem(kind, library.ids[kind], kind)
    key = f"{item.kind}:{item.item_id}"
    confirm = Mock(return_value=True)
    monkeypatch.setattr(MergeConfirmDialog, "confirm_action", confirm)
    with paused_projection(library.session):
        first = queries.validate_identity_availability(key)
        second = queries.validate_identity_availability(key)
        assert first.state == second.state == "unknown"
        coordinator.open_pinned_item(item)
        jobs.pop(0).run()
        confirm.assert_not_called()
        # Also exercise a confirmation already queued by an earlier result.
        coordinator._check_pinned_identity(item, queries, "unpin")
        jobs.pop(0).run()
        assert library.pins.is_pinned(kind=kind, item_id=item.item_id, library_root=library.root)
        gallery.open_pinned_people_query.assert_not_called()
        # Display reads remain usable, especially with an empty restore table.
        faces = library.session.people.repository().get_all_faces()
        pets = library.session.pets.repository().get_all_detections()
        assert faces and pets
        if saved == "empty":
            assert "asset" in {face.asset_id for face in faces}
            assert "asset" in {pet.asset_id for pet in pets}
    prepare_on_reader(library.session)
    assert queries.validate_identity_availability(key).state == "available"
    coordinator.open_pinned_item(item)
    jobs.pop(0).run()
    assert gallery.open_pinned_people_query.call_args.args[0].asset_ids == ["asset"]
    assert library.pins.is_pinned(kind=kind, item_id=item.item_id, library_root=library.root)


@pytest.mark.parametrize("kind", ["person", "pet", "group"])
def test_complete_source_still_allows_removing_truly_empty_pin(
    pinned_library,
    navigation,
    monkeypatch,
    kind,
):
    library = pinned_library
    library.photo.unlink()
    coordinator, queries, gallery, jobs, warning = bind_real_queries(navigation, library)
    item = PinnedSidebarItem(kind, library.ids[kind], kind)
    assert queries.validate_identity_availability(f"{kind}:{item.item_id}").state == "empty"
    monkeypatch.setattr(MergeConfirmDialog, "confirm_action", Mock(return_value=True))
    coordinator.open_pinned_item(item)
    jobs.pop(0).run()
    assert library.pins.is_pinned(kind=kind, item_id=item.item_id, library_root=library.root)
    jobs.pop(0).run()
    assert not library.pins.is_pinned(kind=kind, item_id=item.item_id, library_root=library.root)
    gallery.open_pinned_people_query.assert_not_called()
    warning.assert_not_called()


@pytest.mark.parametrize("kind", ["person", "pet", "group"])
def test_confirmation_recheck_protects_pin_when_recovery_begins(
    pinned_library,
    navigation,
    monkeypatch,
    kind,
):
    library = pinned_library
    photo = library.photo.read_bytes()
    library.photo.unlink()
    coordinator, queries, _, jobs, _ = bind_real_queries(navigation, library)
    item = PinnedSidebarItem(kind, library.ids[kind], kind)
    pause = paused_projection(library.session)
    operation_id = None

    def confirm(**_kwargs):
        nonlocal operation_id
        operation_id = library.session.recognition_mutations.try_prepare(
            "people_restore_projection", {}
        )
        assert operation_id is not None
        library.photo.write_bytes(photo)
        pause.__enter__()
        return True

    monkeypatch.setattr(MergeConfirmDialog, "confirm_action", confirm)
    coordinator.open_pinned_item(item)
    jobs.pop(0).run()
    try:
        jobs.pop(0).run()
        assert library.pins.is_pinned(kind=kind, item_id=item.item_id, library_root=library.root)
        assert queries.validate_identity_availability(f"{kind}:{item.item_id}").state == "unknown"
    finally:
        pause.__exit__(None, None, None)
    assert queries.validate_identity_availability(f"{kind}:{item.item_id}").state == "unknown"
    # Complete the paused journal tail, as the background replay owner would.
    with library.session.recognition_mutations.restore_projection_scope():
        library.session.recognition_mutations.transition(operation_id, "finalized")
    assert queries.validate_identity_availability(f"{kind}:{item.item_id}").state == "available"


@pytest.mark.parametrize("operation_kind", ["people_restore_projection", "pet_restore_projection"])
def test_public_writes_wait_for_projection_journal_tail(pinned_library, operation_kind):
    session = pinned_library.session
    assert session.recognition_mutations.projections_ready()
    operation_id = session.recognition_mutations.try_prepare(operation_kind, {})
    assert operation_id is not None
    assert session.people.merge_identities("person:A", "pet:P") is None
    assert not session.people.rename_cluster("A", "Blocked")
    assert not session.people.set_cluster_hidden("A", True)
    assert session.people.set_identity_card_order(("pet:P", "person:A")) is None
    assert not session.pets.rename_pet("P", "Blocked")
    assert not session.pets.set_pet_hidden("P", True)
    assert (
        session.people.coordinator.submit_detected_batch(
            [DetectedAssetFaces("asset", "photo.jpg", [])],
            distance_threshold=0.6,
            min_samples=1,
        )
        is None
    )
    assert (
        session.pets.coordinator.submit_detected_batch(
            [DetectedAssetPets("asset", "photo.jpg", [])],
            distance_threshold=0.6,
        )
        is None
    )
    writer = session.pets.repository()
    for write in (
        lambda: writer.set_scan_metadata("detector_pipeline_version", "blocked"),
        lambda: writer.set_scan_metadata_many({"detector_pipeline_version": "blocked"}),
        lambda: writer.queue_pet_ids_for_clustering(["P"], target_version="blocked"),
        lambda: writer.prepare_clustering_pipeline(target_version="blocked"),
    ):
        with pytest.raises(ProjectionNotReadyError):
            write()
    assert session.people.repository().state_repository.get_identity_redirects() == []
    assert session.people.repository().get_person_name_map(["A"])["A"] == "Alice"
    assert (
        next(row for row in session.pets.repository().get_pet_summaries() if row.pet_id == "P").name
        == "Miso"
    )
    assert session.recognition_mutations.unfinished_head().operation_id == operation_id


def test_foreground_pin_check_never_performs_bulk_restore(pinned_library, monkeypatch):
    from iPhoto.recognition import restore_snapshot

    library = pinned_library
    for repository in (library.session.people.repository(), library.session.pets.repository()):
        with closing(repository._connect()) as runtime, runtime:
            runtime.execute("DELETE FROM recognition_projection_meta")
    library.session.shutdown()
    library.session = LibrarySession(library.root)
    original = restore_snapshot._prepare_projection_contents

    def background_only(*args, **kwargs):
        assert threading.current_thread() is not threading.main_thread()
        return original(*args, **kwargs)

    monkeypatch.setattr(restore_snapshot, "_prepare_projection_contents", background_only)
    queries = library.session.recognition_queries
    assert queries.validate_identity_availability("person:A").state == "unknown"
    prepare_on_reader(library.session)
    assert queries.validate_identity_availability("person:A").state == "available"


def test_incomplete_group_display_cannot_overwrite_durable_cover(pinned_library, monkeypatch):
    library = pinned_library
    group_id = library.ids["group"]
    assert library.session.people.set_group_cover(group_id, "asset")
    repository = library.session.people.repository()
    state = repository.state_repository
    with closing(state._connect()) as saved:
        before = tuple(
            saved.execute(
                "SELECT cover_asset_id, cover_is_custom FROM people_group_asset_cache WHERE group_id = ?",
                (group_id,),
            ).fetchone()
        )
    with closing(repository._connect()) as runtime, runtime:
        runtime.execute("DELETE FROM recognition_projection_meta")
    monkeypatch.setattr(repository, "_common_asset_rows_for_group_members", lambda _: [])
    assert repository.refresh_group_assets(group_id) == []
    with closing(state._connect()) as saved:
        after = tuple(
            saved.execute(
                "SELECT cover_asset_id, cover_is_custom FROM people_group_asset_cache WHERE group_id = ?",
                (group_id,),
            ).fetchone()
        )
    assert before == after == ("asset", 1)


@pytest.fixture
def unready_pet_metadata_library(pinned_library):
    library = pinned_library
    repository = library.session.pets.repository()
    repository.activate_embedding_generation(
        generation_id=4,
        embedding_pipeline_version="saved-embedding",
        embedding_dimension=3,
        detector_pipeline_version="saved-detector",
    )
    get_global_repository(library.root).update_pet_status("asset", "done")
    library.session.shutdown()
    for suffix in ("", "-wal", "-shm"):
        Path(str(repository.db_path) + suffix).unlink(missing_ok=True)
    library.session = LibrarySession(library.root)
    assert library.session.pets.coordinator is not None
    return library


@pytest.mark.parametrize("method", ["single", "many", "queue", "prepare"])
def test_metadata_writes_cannot_replace_durable_history_from_empty_runtime(
    unready_pet_metadata_library,
    method,
):
    library = unready_pet_metadata_library
    writer = library.session.pets.coordinator._repository()
    assert not writer.projection_ready
    with closing(writer.state_repository._connect()) as state:
        before = (
            state.execute("SELECT * FROM restore_scan_metadata ORDER BY key").fetchall(),
            state.execute(
                "SELECT * FROM restore_embedding_generations ORDER BY generation_id"
            ).fetchall(),
        )
    write = {
        "single": lambda: writer.set_scan_metadata("detector_pipeline_version", "blocked"),
        "many": lambda: writer.set_scan_metadata_many({"detector_pipeline_version": "blocked"}),
        "queue": lambda: writer.queue_pet_ids_for_clustering(["P"], target_version="blocked"),
        "prepare": lambda: writer.prepare_clustering_pipeline(target_version="blocked"),
    }[method]
    with pytest.raises(ProjectionNotReadyError):
        write()
    with closing(writer.state_repository._connect()) as state:
        after = (
            state.execute("SELECT * FROM restore_scan_metadata ORDER BY key").fetchall(),
            state.execute(
                "SELECT * FROM restore_embedding_generations ORDER BY generation_id"
            ).fetchall(),
        )
    assert [list(map(tuple, values)) for values in before] == [
        list(map(tuple, values)) for values in after
    ]
    with closing(writer._connect()) as runtime:
        assert runtime.execute("SELECT 1 FROM scan_metadata").fetchone() is None
        assert (
            runtime.execute("SELECT 1 FROM pet_clustering_consolidation_queue").fetchone() is None
        )


def test_worker_waits_without_resetting_done_rows_and_can_cancel(
    unready_pet_metadata_library,
    monkeypatch,
):
    from iPhoto.library.workers import pet_scan_worker
    from iPhoto.pets.status import PetScanStatusCode

    library = unready_pet_metadata_library
    pipeline = SimpleNamespace(close=Mock())
    monkeypatch.setattr(pet_scan_worker, "PetClusterPipeline", lambda **kwargs: pipeline)
    worker = pet_scan_worker.PetScanWorker(library.root, pet_service=library.session.pets)
    statuses = []

    def cancel_when_waiting(status):
        statuses.append(status)
        if status.code == PetScanStatusCode.RECOVERING:
            worker.cancel()

    worker.statusChanged.connect(cancel_when_waiting)
    worker.finish_input()
    worker.run()
    assert statuses[-1].code == PetScanStatusCode.RECOVERING
    assert (
        get_global_repository(library.root).get_rows_by_ids(["asset"])["asset"]["pet_status"]
        == "done"
    )
    pipeline.close.assert_called_once()


@pytest.mark.parametrize("action", ["rename", "shutdown"])
def test_pin_filesystem_check_does_not_block_edits_or_shutdown(pinned_library, monkeypatch, action):
    session = pinned_library.session
    queries = session.recognition_queries
    original = session.asset_queries.check_asset_presence
    entered, release, attempted = threading.Event(), threading.Event(), threading.Event()
    results, edits = [], []

    def slow_presence(ids):
        if ids:
            entered.set()
            assert release.wait(5)
        return original(ids)

    monkeypatch.setattr(session.asset_queries, "check_asset_presence", slow_presence)
    reader = threading.Thread(
        target=lambda: results.append(queries.validate_identity_availability("person:A"))
    )
    reader.start()
    assert entered.wait(3)

    def edit():
        if action == "rename":
            edits.append(session.people.rename_cluster("A", "Allowed"))
        else:
            session.shutdown()
            edits.append(True)
        attempted.set()

    writer = threading.Thread(target=edit)
    writer.start()
    try:
        assert attempted.wait(1)
        assert edits == [True]
    finally:
        release.set()
        reader.join(3)
        writer.join(3)
    assert not reader.is_alive() and not writer.is_alive()
    assert results[0].state == ("available" if action == "rename" else "unknown")
