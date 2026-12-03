"""Tests for NavigationCoordinator Location and cluster-gallery binder flows."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import numpy as np

import iPhoto.gui.coordinators.navigation_coordinator as navigation_coordinator_module
from iPhoto.bootstrap.library_session import create_headless_library_session
from iPhoto.cache.index_store import get_global_repository
from iPhoto.domain.models.query import AssetQuery
from iPhoto.gui.coordinators.navigation_coordinator import NavigationCoordinator
from iPhoto.gui.services.pinned_items_service import PinnedItemsService, PinnedSidebarItem
from iPhoto.gui.viewmodels.gallery_collection_store import GalleryCollectionStore
from iPhoto.gui.viewmodels.gallery_viewmodel import GalleryViewModel
from iPhoto.pets.index_coordinator import PetSnapshotEvent
from iPhoto.pets.records import PetDetectionRecord, PetRecord
from iPhoto.pets.repository_utils import utc_now_iso
from iPhoto.settings.manager import SettingsManager


def _make_coordinator(
    *,
    current_album_root: Path | None = None,
    gallery_active: bool = True,
    pinned_items_service=None,
) -> NavigationCoordinator:
    sidebar = MagicMock()
    router = MagicMock()
    router.is_gallery_view_active.return_value = gallery_active
    router.gallery_page.return_value = MagicMock()
    router.map_view.return_value = MagicMock()

    facade = MagicMock()
    if current_album_root is not None:
        facade.current_album.root.resolve.return_value = current_album_root.resolve()
    else:
        facade.current_album = None

    context = MagicMock()
    gallery_vm = MagicMock()
    gallery_vm.static_selection.value = None
    gallery_vm.bind_library_requested = MagicMock()
    gallery_vm.route_requested = MagicMock()
    gallery_vm.detail_requested = MagicMock()
    gallery_vm.map_assets_changed = MagicMock()
    gallery_vm.cluster_gallery_mode_changed = MagicMock()
    gallery_vm.sidebar_path_requested = MagicMock()

    return NavigationCoordinator(
        sidebar=sidebar,
        router=router,
        gallery_vm=gallery_vm,
        context=context,
        facade=facade,
        pinned_items_service=pinned_items_service,
    )


def test_open_location_view_delegates_to_gallery_vm() -> None:
    coord = _make_coordinator()

    coord.open_location_view()

    coord._gallery_vm.open_location_map.assert_called_once_with()
    coord._context.library.get_geotagged_assets.assert_not_called()


def test_open_people_view_delegates_to_gallery_vm() -> None:
    coord = _make_coordinator()

    coord.open_people_view()

    coord._gallery_vm.open_people_dashboard.assert_called_once_with()


def test_open_cluster_gallery_delegates_to_gallery_vm() -> None:
    coord = _make_coordinator()
    assets = [MagicMock(), MagicMock()]

    coord.open_cluster_gallery(assets)

    coord._gallery_vm.open_cluster_gallery.assert_called_once_with(assets)


def test_open_location_asset_delegates_to_gallery_vm() -> None:
    coord = _make_coordinator()

    coord.open_location_asset("nested/b.jpg")

    coord._gallery_vm.open_location_asset.assert_called_once_with("nested/b.jpg")


def test_open_pinned_album_delegates_to_gallery_vm(tmp_path: Path) -> None:
    coord = _make_coordinator()
    target = tmp_path / "Trips"
    target.mkdir()

    coord.open_pinned_item(PinnedSidebarItem(kind="album", item_id=str(target), label="Trips"))

    coord._gallery_vm.open_pinned_album.assert_called_once_with(target)


def test_open_pinned_missing_album_warns_and_prunes(tmp_path: Path, monkeypatch) -> None:
    pinned_items_service = MagicMock()
    coord = _make_coordinator(pinned_items_service=pinned_items_service)
    coord._context.library.root.return_value = tmp_path
    warnings: list[str] = []
    monkeypatch.setattr(
        navigation_coordinator_module.dialogs,
        "show_warning",
        lambda _parent, message, title="iPhoto": warnings.append(message),
    )

    coord.open_pinned_item(PinnedSidebarItem(kind="album", item_id=str(tmp_path / "Missing"), label="Trips"))

    coord._gallery_vm.open_pinned_album.assert_not_called()
    pinned_items_service.prune_missing_album.assert_called_once_with(
        tmp_path / "Missing",
        library_root=tmp_path,
    )
    assert warnings == [
        "Pinned album 'Trips' is no longer available and will be removed from the sidebar."
    ]


def test_open_pinned_pet_uses_session_before_people_dashboard_loads(tmp_path: Path) -> None:
    pins = MagicMock()
    coord = _make_coordinator(pinned_items_service=pins)
    coord._context.library.root.return_value = tmp_path
    coord._context.library.people_service = None
    coord._context.library.pet_service = None
    query = AssetQuery(asset_ids=["pet-photo"])
    pets = MagicMock()
    pets.build_pet_query.return_value = query
    coord._context.library_session = SimpleNamespace(library_root=tmp_path, pets=pets)

    coord.open_pinned_item(PinnedSidebarItem(kind="pet", item_id="pet-a", label="Miso"))

    pets.build_pet_query.assert_called_once_with("pet-a")
    pets.has_pet_identity.assert_not_called()
    coord._gallery_vm.open_pinned_people_query.assert_called_once_with(
        query, kind="pet", entity_id="pet-a"
    )
    pins.prune_missing_entity.assert_not_called()
    coord._context.library.activate_recognition_scans.assert_not_called()


def test_pinned_pet_survives_an_empty_runtime_snapshot(tmp_path: Path, monkeypatch, qapp) -> None:
    root = tmp_path / "Library"
    root.mkdir()
    session = create_headless_library_session(root)
    try:
        pets = session.pets
        assert pets is not None
        repository = pets.repository()
        assert repository is not None
        timestamp = utc_now_iso()
        embedding = np.asarray([1.0, 0.0, 0.0], dtype=np.float32)
        detection = PetDetectionRecord(
            detection_id="detection-a",
            pet_key="v2:pet-a",
            asset_id="asset-a",
            asset_rel="pets.jpg",
            box_x=0,
            box_y=0,
            box_w=80,
            box_h=80,
            confidence=0.9,
            embedding=embedding,
            embedding_dim=3,
            embedding_model="dinov2_vits14",
            detector_model="yolox_nano_coco",
            thumbnail_path=None,
            pet_id="pet-a",
            detected_at=timestamp,
            image_width=120,
            image_height=120,
        )
        record = PetRecord(
            pet_id="pet-a",
            name="Miso",
            key_detection_id="detection-a",
            detection_count=1,
            center_embedding=embedding,
            embedding_dim=3,
            created_at=timestamp,
            updated_at=timestamp,
        )
        repository.replace_all([detection], [record])
        settings = SettingsManager(path=tmp_path / "settings.json")
        settings.load()
        pins = PinnedItemsService(settings, pet_service_getter=lambda _root: pets)
        pins.pin_pet("pet-a", "Miso", library_root=root)
        pins.pin_pet("missing", "Missing", library_root=root)
        get_global_repository(root).write_rows(
            [
                {
                    "rel": filename,
                    "id": asset_id,
                    "media_type": 0,
                    "thumbnail_state": "ready",
                    "thumb_cache_key": f"thumb-{asset_id}",
                }
                for filename, asset_id in [(detection.asset_rel, detection.asset_id), ("other.jpg", "other")]
            ]
        )
        context = SimpleNamespace(
            library=SimpleNamespace(root=lambda: root), library_session=session
        )
        facade = MagicMock()
        store = GalleryCollectionStore(session.asset_queries, library_root=root)
        gallery = GalleryViewModel(
            store=store, context=context, facade=facade, asset_state_service=None
        )
        coord = NavigationCoordinator(
            sidebar=MagicMock(),
            router=MagicMock(),
            gallery_vm=gallery,
            context=context,
            facade=facade,
            pinned_items_service=pins,
        )
        warn = MagicMock()
        monkeypatch.setattr(navigation_coordinator_module.dialogs, "show_warning", warn)

        repository.replace_all([], [])
        assert pets.has_pet_identity("pet-a")
        assert not pins.prune_missing_people_entities(root, pet_ids=("pet-a", "missing"))
        saved_pins = pins.items_for_library(root)
        pin = next(item for item in saved_pins if item.item_id == "pet-a")
        assert pin.item_id == "pet-a"

        from iPhoto.gui.ui.widgets.people_dashboard_dialogs import MergeConfirmDialog
        import time

        monkeypatch.setattr(MergeConfirmDialog, "confirm_action", lambda **kwargs: False)
        coord.open_pinned_item(pin)
        deadline = time.monotonic() + 2.0
        while gallery.current_section.value != "pinned_people_gallery" and time.monotonic() < deadline:
            qapp.processEvents()
            time.sleep(0.005)
        warn.assert_not_called()
        assert pins.items_for_library(root) == saved_pins
        assert gallery.current_section.value == "pinned_people_gallery"
        assert store.count() == 0

        repository.replace_all([detection], [record])
        gallery.handle_people_snapshot_committed(
            PetSnapshotEvent(library_root=root, revision=1, changed_pet_ids=("pet-a",))
        )
        assert store.count() == 1
        asset = store.asset_at(0)
        assert asset is not None and asset.id == "asset-a"

        repository.replace_all([], [])
        gallery.handle_people_snapshot_committed(
            PetSnapshotEvent(library_root=root, revision=2, changed_pet_ids=("pet-a",))
        )
        assert store.count() == 0
        assert pins.items_for_library(root) == saved_pins
    finally:
        session.shutdown()


def test_open_pinned_person_keeps_valid_empty_pin(tmp_path: Path, monkeypatch) -> None:
    pinned_items_service = MagicMock()
    coord = _make_coordinator(pinned_items_service=pinned_items_service)
    coord._context.library.root.return_value = tmp_path

    class _StubPeopleService:
        def library_root(self) -> Path:
            return tmp_path

        def build_cluster_query(self, person_id: str) -> AssetQuery:
            return AssetQuery(asset_ids=[])

        def has_cluster(self, person_id: str) -> bool:
            return True

    coord._context.library.people_service = _StubPeopleService()

    coord.open_pinned_item(PinnedSidebarItem(kind="person", item_id="person-a", label="Alice"))

    coord._gallery_vm.open_pinned_people_query.assert_called_once_with(
        AssetQuery(asset_ids=[]),
        kind="person",
        entity_id="person-a",
    )
    pinned_items_service.prune_missing_entity.assert_not_called()


def test_open_pinned_missing_person_retains_unverified_pin(tmp_path: Path, monkeypatch) -> None:
    pinned_items_service = MagicMock()
    coord = _make_coordinator(pinned_items_service=pinned_items_service)
    coord._context.library.root.return_value = tmp_path
    warnings: list[str] = []

    class _StubPeopleService:
        def library_root(self) -> Path:
            return tmp_path

        def build_cluster_query(self, person_id: str) -> AssetQuery:
            return AssetQuery(asset_ids=[])

        def has_cluster(self, person_id: str) -> bool:
            return False

    coord._context.library.people_service = _StubPeopleService()
    monkeypatch.setattr(
        navigation_coordinator_module.dialogs,
        "show_warning",
        lambda _parent, message, title="iPhoto": warnings.append(message),
    )

    coord.open_pinned_item(
        PinnedSidebarItem(kind="person", item_id="missing-person", label="Ghost")
    )

    coord._gallery_vm.open_pinned_people_query.assert_not_called()
    pinned_items_service.prune_missing_entity.assert_not_called()
    assert warnings == ["This pinned item's photos could not be checked. Please try again."]


def test_open_pinned_missing_group_warns_and_retains_pin(tmp_path: Path, monkeypatch) -> None:
    pinned_items_service = MagicMock()
    coord = _make_coordinator(pinned_items_service=pinned_items_service)
    coord._context.library.root.return_value = tmp_path
    warnings: list[str] = []

    class _StubPeopleService:
        def library_root(self) -> Path:
            return tmp_path

        def build_group_query(self, group_id: str) -> AssetQuery:
            return AssetQuery(asset_ids=[])

        def has_group(self, group_id: str) -> bool:
            return False

    coord._context.library.people_service = _StubPeopleService()
    monkeypatch.setattr(
        navigation_coordinator_module.dialogs,
        "show_warning",
        lambda _parent, message, title="iPhoto": warnings.append(message),
    )

    coord.open_pinned_item(
        PinnedSidebarItem(kind="group", item_id="missing-group", label="Group 1")
    )

    coord._gallery_vm.open_pinned_people_query.assert_not_called()
    pinned_items_service.prune_missing_entity.assert_not_called()
    assert warnings == ["This pinned item's photos could not be checked. Please try again."]


def test_open_pinned_person_does_not_prune_on_people_service_error(
    tmp_path: Path,
    monkeypatch,
) -> None:
    pinned_items_service = MagicMock()
    coord = _make_coordinator(pinned_items_service=pinned_items_service)
    coord._context.library.root.return_value = tmp_path
    warnings: list[str] = []

    class _StubPeopleService:
        def library_root(self) -> Path:
            return tmp_path

        def build_cluster_query(self, person_id: str) -> AssetQuery:
            raise RuntimeError("face index unavailable")

    coord._context.library.people_service = _StubPeopleService()
    monkeypatch.setattr(
        navigation_coordinator_module.dialogs,
        "show_warning",
        lambda _parent, message, title="iPhoto": warnings.append(message),
    )

    coord.open_pinned_item(PinnedSidebarItem(kind="person", item_id="person-a", label="Alice"))

    coord._gallery_vm.open_pinned_people_query.assert_not_called()
    pinned_items_service.prune_missing_entity.assert_not_called()
    assert warnings == []


def test_open_pinned_group_does_not_prune_on_people_service_error(
    tmp_path: Path,
    monkeypatch,
) -> None:
    pinned_items_service = MagicMock()
    coord = _make_coordinator(pinned_items_service=pinned_items_service)
    coord._context.library.root.return_value = tmp_path
    warnings: list[str] = []

    class _StubPeopleService:
        def library_root(self) -> Path:
            return tmp_path

        def build_group_query(self, group_id: str) -> AssetQuery:
            raise RuntimeError("face index unavailable")

    coord._context.library.people_service = _StubPeopleService()
    monkeypatch.setattr(
        navigation_coordinator_module.dialogs,
        "show_warning",
        lambda _parent, message, title="iPhoto": warnings.append(message),
    )

    coord.open_pinned_item(PinnedSidebarItem(kind="group", item_id="group-a", label="Group 1"))

    coord._gallery_vm.open_pinned_people_query.assert_not_called()
    pinned_items_service.prune_missing_entity.assert_not_called()
    assert warnings == []


def test_open_pinned_people_does_not_fallback_without_bound_service(tmp_path: Path) -> None:
    pinned_items_service = MagicMock()
    coord = _make_coordinator(pinned_items_service=pinned_items_service)
    coord._context.library.root.return_value = tmp_path

    coord.open_pinned_item(PinnedSidebarItem(kind="person", item_id="person-a", label="Alice"))

    coord._gallery_vm.open_pinned_people_query.assert_not_called()
    pinned_items_service.prune_missing_entity.assert_not_called()


def test_route_requested_updates_router() -> None:
    coord = _make_coordinator()

    coord._handle_route_requested("gallery")
    coord._handle_route_requested("people")
    coord._handle_route_requested("map")
    coord._handle_route_requested("albums_dashboard")
    coord._handle_route_requested("detail")

    coord._router.show_gallery.assert_called_once_with()
    coord._router.show_people.assert_called_once_with()
    coord._router.show_map.assert_called_once_with()
    coord._router.show_albums_dashboard.assert_called_once_with()
    coord._router.show_detail.assert_called_once_with()


def test_detail_requested_uses_detail_navigation_port() -> None:
    coord = _make_coordinator()
    playback = MagicMock()
    coord.set_detail_navigation_port(playback)

    coord._handle_detail_requested(3)

    playback.play_asset.assert_called_once_with(3)


def test_cluster_gallery_mode_signal_updates_header() -> None:
    coord = _make_coordinator()
    coord._gallery_vm.cluster_gallery_back_tooltip.return_value = "Return to People"

    coord._handle_cluster_gallery_mode_changed(True)
    coord._handle_cluster_gallery_mode_changed(False)

    assert coord._router.gallery_page().set_cluster_gallery_mode.call_count == 2
    coord._router.gallery_page().set_cluster_gallery_mode.assert_any_call(
        True,
        back_tooltip="Return to People",
    )
