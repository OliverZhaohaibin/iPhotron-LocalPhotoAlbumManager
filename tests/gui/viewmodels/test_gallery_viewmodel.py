from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import numpy as np
import pytest

from iPhoto.config import DEFAULT_EXCLUDE, DEFAULT_INCLUDE, RECENTLY_DELETED_DIR_NAME
from iPhoto.cache.index_store import get_global_repository, reset_global_repository
from iPhoto.domain.models.core import MediaType
from iPhoto.people.index_coordinator import PeopleSnapshotEvent, reset_people_index_coordinators
from iPhoto.people.repository import FaceRecord, FaceRepository, PersonRecord
from iPhoto.people.service import PeopleService
from iPhoto.gui.viewmodels.gallery_viewmodel import GalleryViewModel
from iPhoto.domain.models.query import AssetQuery


class _FakeSignal:
    def __init__(self) -> None:
        self._handlers: list = []

    def connect(self, handler) -> None:
        self._handlers.append(handler)

    def emit(self, *args) -> None:
        for handler in list(self._handlers):
            handler(*args)


class FakeLocationTrashService:
    def __init__(self, library_root: Path | None = None) -> None:
        self._library_root = library_root
        self.deleted_root = (
            library_root / RECENTLY_DELETED_DIR_NAME if library_root is not None else None
        )
        self.locationAssetsLoaded = _FakeSignal()
        self.errorRaised = _FakeSignal()
        self.prepared_calls = 0
        self.location_requests = 0

    def prepare_recently_deleted(self) -> Path | None:
        self.prepared_calls += 1
        return self.deleted_root

    def request_location_assets(self) -> tuple[int, Path] | None:
        if self._library_root is None:
            return None
        self.location_requests += 1
        return self.location_requests, self._library_root


def _make_vm(
    *,
    library_root: Path | None = None,
    location_trash_service: FakeLocationTrashService | None = None,
    people_service=None,
    return_service: bool = False,
):
    store = MagicMock()
    context = MagicMock()
    context.library.root.return_value = library_root
    context.library.people_service = people_service
    context.library.location_service = None
    facade = MagicMock()
    asset_state_service = MagicMock()
    nav_service = location_trash_service or FakeLocationTrashService(library_root)
    vm = GalleryViewModel(
        store=store,
        context=context,
        facade=facade,
        asset_state_service=asset_state_service,
        location_trash_service=nav_service,
    )
    result = (vm, store, context, facade, asset_state_service, nav_service)
    if return_service:
        return result
    return result[:-1]


def _face_repository(library_root: Path) -> FaceRepository:
    faces_root = library_root / ".iPhoto" / "faces"
    return FaceRepository(faces_root / "face_index.db", faces_root / "face_state.db")


@pytest.fixture(autouse=True)
def _stub_location_names(monkeypatch) -> None:
    monkeypatch.setattr(
        "iPhoto.library.geo_aggregator.resolve_location_name",
        lambda gps: f"{gps.get('lat')},{gps.get('lon')}",
    )


def test_open_album_loads_recursive_album_query(tmp_path: Path) -> None:
    album = tmp_path / "Paris"
    album.mkdir()
    vm, store, context, facade, _asset_service = _make_vm(library_root=tmp_path)
    facade.open_album.return_value = SimpleNamespace(root=album)

    routes = []
    vm.route_requested.connect(routes.append)
    vm.open_album(album)

    store.load_selection.assert_called_once()
    query = store.load_selection.call_args.kwargs["query"]
    assert query.album_path == "Paris"
    assert query.include_subalbums is True
    assert routes == ["gallery"]
    context.remember_album.assert_called_once_with(album)


def test_album_rename_retargets_current_gallery_query(tmp_path: Path) -> None:
    old_album = tmp_path / "Trips"
    new_album = tmp_path / "Renamed Trips"
    old_album.mkdir()
    new_album.mkdir()
    vm, store, context, facade, _asset_service = _make_vm(library_root=tmp_path)
    facade.open_album.return_value = SimpleNamespace(root=old_album)
    vm.open_album(old_album)
    store.load_selection.reset_mock()
    context.remember_album.reset_mock()
    facade.open_album.return_value = SimpleNamespace(root=new_album)

    vm.handle_album_renamed(old_album, new_album)

    facade.open_album.assert_called_with(new_album)
    context.remember_album.assert_called_once_with(new_album)
    store.load_selection.assert_called_once()
    active_root = store.load_selection.call_args.args[0]
    query = store.load_selection.call_args.kwargs["query"]
    assert active_root == new_album
    assert query.album_path == "Renamed Trips"
    assert query.include_subalbums is True
    assert vm.active_root.value == new_album


def test_parent_album_rename_retargets_open_child_album(tmp_path: Path) -> None:
    old_parent = tmp_path / "Trips"
    old_child = old_parent / "Paris"
    new_parent = tmp_path / "Renamed Trips"
    new_child = new_parent / "Paris"
    old_child.mkdir(parents=True)
    new_child.mkdir(parents=True)
    vm, store, context, facade, _asset_service = _make_vm(library_root=tmp_path)
    facade.open_album.return_value = SimpleNamespace(root=old_child)
    vm.open_album(old_child)
    store.load_selection.reset_mock()
    context.remember_album.reset_mock()
    facade.open_album.return_value = SimpleNamespace(root=new_child)

    vm.handle_album_renamed(old_parent, new_parent)

    facade.open_album.assert_called_with(new_child)
    context.remember_album.assert_called_once_with(new_child)
    store.load_selection.assert_called_once()
    active_root = store.load_selection.call_args.args[0]
    query = store.load_selection.call_args.kwargs["query"]
    assert active_root == new_child
    assert query.album_path == "Renamed Trips/Paris"
    assert query.include_subalbums is True
    assert vm.active_root.value == new_child


def test_open_all_photos_loads_root_query(tmp_path: Path) -> None:
    vm, store, _context, _facade, _asset_service = _make_vm(library_root=tmp_path)

    vm.open_all_photos()

    store.load_selection.assert_called_once()
    query = store.load_selection.call_args.kwargs["query"]
    assert query.album_path is None
    assert vm.static_selection.value == "All Photos"


def test_open_recently_deleted_uses_deleted_root(tmp_path: Path) -> None:
    library_root = tmp_path / "Library"
    deleted_root = library_root / RECENTLY_DELETED_DIR_NAME
    location_service = FakeLocationTrashService(library_root)
    location_service.deleted_root = deleted_root
    vm, store, context, _facade, _asset_service, nav_service = _make_vm(
        library_root=library_root,
        location_trash_service=location_service,
        return_service=True,
    )

    vm.open_recently_deleted()

    store.load_selection.assert_called_once()
    active_root = store.load_selection.call_args.args[0]
    query = store.load_selection.call_args.kwargs["query"]
    assert active_root == deleted_root
    assert query.album_path == RECENTLY_DELETED_DIR_NAME
    assert nav_service.prepared_calls == 1
    context.library.ensure_deleted_directory.assert_not_called()


def test_open_filtered_collection_sets_media_types(tmp_path: Path) -> None:
    vm, store, _context, _facade, _asset_service = _make_vm(library_root=tmp_path)

    vm.open_filtered_collection("Videos", media_types=[MediaType.VIDEO])

    query = store.load_selection.call_args.kwargs["query"]
    assert query.media_types == [MediaType.VIDEO]


def test_paths_for_rows_loads_sparse_rows_before_returning_paths(tmp_path: Path) -> None:
    vm, store, _context, _facade, _asset_service = _make_vm(library_root=tmp_path)
    dto = SimpleNamespace(abs_path=tmp_path / "deep.jpg")
    store.asset_at.side_effect = [None, dto]

    assert vm.paths_for_rows([360]) == [tmp_path / "deep.jpg"]

    store.ensure_row_loaded.assert_called_once_with(360)


def test_items_for_rows_loads_sparse_rows_before_returning_assets(tmp_path: Path) -> None:
    vm, store, _context, _facade, _asset_service = _make_vm(library_root=tmp_path)
    dto = SimpleNamespace(abs_path=tmp_path / "deep.jpg")
    store.asset_at.side_effect = [None, dto]

    assert vm.items_for_rows([360]) == [dto]

    store.ensure_row_loaded.assert_called_once_with(360)


def test_open_location_map_requests_assets_before_routing_to_the_view(tmp_path: Path) -> None:
    vm, _store, context, _facade, _asset_service, nav_service = _make_vm(
        library_root=tmp_path,
        return_service=True,
    )

    request_counts_at_route = []
    vm.route_requested.connect(lambda _view: request_counts_at_route.append(nav_service.location_requests))
    vm.open_location_map()

    assert request_counts_at_route == [1]
    assert vm.location_session.request_serial == 1
    context.library.get_geotagged_assets.assert_not_called()


def test_open_location_asset_opens_singleton_cluster_gallery(tmp_path: Path) -> None:
    vm, store, _context, _facade, _asset_service = _make_vm(library_root=tmp_path)
    assets = [
        SimpleNamespace(library_relative="a.jpg", absolute_path=tmp_path / "a.jpg"),
        SimpleNamespace(library_relative="nested/b.jpg", absolute_path=tmp_path / "nested" / "b.jpg"),
    ]
    serial = vm.location_session.begin_load(tmp_path)
    assert vm.location_session.accept_loaded(serial, tmp_path, assets)

    requested = []
    cluster_mode = []
    routes = []
    vm.detail_requested.connect(requested.append)
    vm.cluster_gallery_mode_changed.connect(cluster_mode.append)
    vm.route_requested.connect(routes.append)
    vm.open_location_asset("nested/b.jpg")

    selected_asset = assets[1]
    store.load_selection.assert_called_once_with(
        tmp_path,
        direct_assets=[selected_asset],
        library_root=tmp_path,
    )
    store.row_for_path.assert_not_called()
    assert requested == []
    assert routes == ["gallery"]
    assert cluster_mode == [True]
    assert vm.current_section.value == "cluster_gallery"
    assert vm.current_direct_assets.value == [selected_asset]
    assert vm.can_return_to_map.value is True
    assert vm.is_in_cluster_gallery() is True
    assert vm.location_session.mode == "cluster_gallery"


def test_return_to_map_from_singleton_location_cluster_reuses_snapshot(tmp_path: Path) -> None:
    vm, _store, _context, _facade, _asset_service = _make_vm(library_root=tmp_path)
    assets = [SimpleNamespace(library_relative="a.jpg", absolute_path=tmp_path / "a.jpg")]
    serial = vm.location_session.begin_load(tmp_path)
    assert vm.location_session.accept_loaded(serial, tmp_path, assets)
    vm.open_location_asset("a.jpg")

    routes = []
    map_payloads = []
    vm.route_requested.connect(routes.append)
    vm.map_assets_changed.connect(lambda loaded_assets, root: map_payloads.append((loaded_assets, root)))

    vm.return_to_map_from_cluster_gallery()

    assert routes == ["map"]
    assert map_payloads == [(assets, tmp_path)]


def test_location_scan_batch_updates_map_snapshot_incrementally(tmp_path: Path) -> None:
    vm, _store, _context, _facade, _asset_service = _make_vm(library_root=tmp_path)
    existing = SimpleNamespace(library_relative="a.jpg", absolute_path=tmp_path / "a.jpg")
    serial = vm.location_session.begin_load(tmp_path)
    assert vm.location_session.accept_loaded(serial, tmp_path, [existing])
    vm.location_session.set_mode("map")

    payloads = []
    vm.map_assets_changed.connect(lambda loaded_assets, root: payloads.append((loaded_assets, root)))

    vm.handle_location_scan_batch(
        SimpleNamespace(
            root=tmp_path / "Album",
            rows=[
                {
                    "rel": "Album/new.jpg",
                    "id": "asset-2",
                    "gps": {"lat": 52.5, "lon": 13.4},
                    "mime": "image/jpeg",
                    "parent_album_path": "Album",
                }
            ],
        )
    )

    snapshot = vm.location_session.full_assets()
    assert [asset.library_relative for asset in snapshot] == ["Album/new.jpg", "a.jpg"]
    assert payloads[-1] == (snapshot, tmp_path)


def test_location_scan_batch_updates_map_snapshot_with_ready_rows(tmp_path: Path) -> None:
    vm, _store, _context, _facade, _asset_service = _make_vm(library_root=tmp_path)
    existing = SimpleNamespace(library_relative="a.jpg", absolute_path=tmp_path / "a.jpg")
    serial = vm.location_session.begin_load(tmp_path)
    assert vm.location_session.accept_loaded(serial, tmp_path, [existing])
    vm.location_session.set_mode("map")

    payloads = []
    vm.map_assets_changed.connect(lambda loaded_assets, root: payloads.append((loaded_assets, root)))

    vm.handle_location_scan_batch(
        SimpleNamespace(
            root=tmp_path / "Album",
            rows=[
                {
                    "rel": "Album/new.jpg",
                    "id": "asset-2",
                    "gps": {"lat": 52.5, "lon": 13.4},
                    "mime": "image/jpeg",
                    "parent_album_path": "Album",
                    "thumbnail_state": "ready",
                    "micro_thumbnail": b"thumb",
                }
            ],
        )
    )

    snapshot = vm.location_session.full_assets()
    assert [asset.library_relative for asset in snapshot] == ["Album/new.jpg", "a.jpg"]
    assert payloads[-1] == (snapshot, tmp_path)


def test_location_scan_batch_uses_session_location_service(tmp_path: Path) -> None:
    vm, _store, context, _facade, _asset_service = _make_vm(library_root=tmp_path)
    serial = vm.location_session.begin_load(tmp_path)
    assert vm.location_session.accept_loaded(serial, tmp_path, [])
    vm.location_session.set_mode("map")
    converted = SimpleNamespace(
        library_relative="Album/from-session.jpg",
        absolute_path=tmp_path / "Album" / "from-session.jpg",
    )
    context.library.location_service = MagicMock()
    context.library.location_service.asset_from_row.return_value = converted

    vm.handle_location_scan_batch(
        SimpleNamespace(
            root=tmp_path / "Album",
            rows=[
                {
                    "rel": "Album/new.jpg",
                    "id": "asset-2",
                    "gps": {"lat": 52.5, "lon": 13.4},
                    "mime": "image/jpeg",
                    "parent_album_path": "Album",
                }
            ],
        )
    )

    context.library.location_service.asset_from_row.assert_called_once()
    assert vm.location_session.full_assets() == [converted]


def test_location_scan_batch_removes_assets_that_no_longer_qualify(tmp_path: Path) -> None:
    vm, _store, _context, _facade, _asset_service = _make_vm(library_root=tmp_path)
    existing = SimpleNamespace(library_relative="Album/new.jpg", absolute_path=tmp_path / "Album" / "new.jpg")
    serial = vm.location_session.begin_load(tmp_path)
    assert vm.location_session.accept_loaded(serial, tmp_path, [existing])
    vm.location_session.set_mode("map")

    payloads = []
    vm.map_assets_changed.connect(lambda loaded_assets, root: payloads.append((loaded_assets, root)))

    vm.handle_location_scan_batch(
        SimpleNamespace(
            root=tmp_path / "Album",
            rows=[{"rel": "Album/new.jpg", "id": "asset-2", "live_role": 1}],
        )
    )

    snapshot = vm.location_session.full_assets()
    assert snapshot == []
    assert payloads[-1] == (snapshot, tmp_path)


def test_location_scan_batch_updates_cluster_snapshot_without_ready_details(tmp_path: Path) -> None:
    vm, _store, _context, _facade, _asset_service = _make_vm(library_root=tmp_path)
    serial = vm.location_session.begin_load(tmp_path)
    assert vm.location_session.accept_loaded(serial, tmp_path, [])
    vm.location_session.set_mode("cluster_gallery")

    payloads = []
    vm.map_assets_changed.connect(lambda loaded_assets, root: payloads.append((loaded_assets, root)))

    vm.handle_location_scan_batch(
        SimpleNamespace(
            root=tmp_path,
            rows=[
                {
                    "rel": "Album/new.jpg",
                    "id": "asset-2",
                    "gps": {"lat": 52.5, "lon": 13.4},
                    "mime": "image/jpeg",
                    "parent_album_path": "Album",
                }
            ],
        )
    )

    assert payloads == []
    assert vm.location_session.resolve_asset("Album/new.jpg") is not None


def test_location_scan_batch_updates_cluster_snapshot_with_ready_rows(tmp_path: Path) -> None:
    vm, _store, _context, _facade, _asset_service = _make_vm(library_root=tmp_path)
    serial = vm.location_session.begin_load(tmp_path)
    assert vm.location_session.accept_loaded(serial, tmp_path, [])
    vm.location_session.set_mode("cluster_gallery")

    payloads = []
    vm.map_assets_changed.connect(lambda loaded_assets, root: payloads.append((loaded_assets, root)))

    vm.handle_location_scan_batch(
        SimpleNamespace(
            root=tmp_path,
            rows=[
                {
                    "rel": "Album/new.jpg",
                    "id": "asset-2",
                    "gps": {"lat": 52.5, "lon": 13.4},
                    "mime": "image/jpeg",
                    "parent_album_path": "Album",
                    "thumbnail_state": "ready",
                    "micro_thumbnail": b"thumb",
                }
            ],
        )
    )

    assert payloads == []
    assert vm.location_session.resolve_asset("Album/new.jpg") is not None


def test_location_scan_finished_rebuilds_snapshot_and_refreshes_map(tmp_path: Path) -> None:
    vm, _store, _context, _facade, _asset_service, nav_service = _make_vm(
        library_root=tmp_path,
        return_service=True,
    )
    existing = SimpleNamespace(library_relative="a.jpg", absolute_path=tmp_path / "a.jpg")
    refreshed = SimpleNamespace(library_relative="Album/final.jpg", absolute_path=tmp_path / "Album" / "final.jpg")
    serial = vm.location_session.begin_load(tmp_path)
    assert vm.location_session.accept_loaded(serial, tmp_path, [existing])
    vm.location_session.set_mode("map")

    payloads = []
    vm.map_assets_changed.connect(lambda loaded_assets, root: payloads.append((loaded_assets, root)))

    vm.handle_location_scan_finished(tmp_path / "Album", True)
    assert nav_service.location_requests == 1
    nav_service.locationAssetsLoaded.emit(1, tmp_path, [refreshed])

    snapshot = vm.location_session.full_assets()
    assert snapshot == [refreshed]
    assert payloads[-1] == (snapshot, tmp_path)


def test_location_scan_updates_ignore_unrelated_scan_roots(tmp_path: Path) -> None:
    vm, _store, _context, _facade, _asset_service = _make_vm(library_root=tmp_path)
    serial = vm.location_session.begin_load(tmp_path)
    assert vm.location_session.accept_loaded(serial, tmp_path, [])
    vm.location_session.set_mode("map")

    payloads = []
    vm.map_assets_changed.connect(lambda loaded_assets, root: payloads.append((loaded_assets, root)))

    other_root = tmp_path.parent / "OtherLibrary"
    vm.handle_location_scan_batch(
        SimpleNamespace(
            root=other_root,
            rows=[
                {
                    "rel": "Album/new.jpg",
                    "gps": {"lat": 52.5, "lon": 13.4},
                    "mime": "image/jpeg",
                }
            ],
        )
    )
    vm.handle_location_scan_finished(other_root, True)

    assert payloads == []
    assert vm.location_session.full_assets() == []


def test_location_scan_batch_invalidates_cached_snapshot_without_ready_details(tmp_path: Path) -> None:
    vm, _store, _context, _facade, _asset_service = _make_vm(library_root=tmp_path)
    existing = SimpleNamespace(library_relative="a.jpg", absolute_path=tmp_path / "a.jpg")
    serial = vm.location_session.begin_load(tmp_path)
    assert vm.location_session.accept_loaded(serial, tmp_path, [existing])
    vm.location_session.set_mode("inactive")

    vm.handle_location_scan_batch(
        SimpleNamespace(
            root=tmp_path / "Album",
            rows=[
                {
                    "rel": "Album/new.jpg",
                    "id": "asset-2",
                    "gps": {"lat": 52.5, "lon": 13.4},
                    "mime": "image/jpeg",
                    "parent_album_path": "Album",
                }
            ],
        )
    )

    assert vm.location_session.invalidated is True


def test_location_scan_batch_invalidates_cached_snapshot_with_ready_rows(tmp_path: Path) -> None:
    vm, _store, _context, _facade, _asset_service = _make_vm(library_root=tmp_path)
    existing = SimpleNamespace(library_relative="a.jpg", absolute_path=tmp_path / "a.jpg")
    serial = vm.location_session.begin_load(tmp_path)
    assert vm.location_session.accept_loaded(serial, tmp_path, [existing])
    vm.location_session.set_mode("inactive")

    vm.handle_location_scan_batch(
        SimpleNamespace(
            root=tmp_path / "Album",
            rows=[
                {
                    "rel": "Album/new.jpg",
                    "id": "asset-2",
                    "gps": {"lat": 52.5, "lon": 13.4},
                    "mime": "image/jpeg",
                    "parent_album_path": "Album",
                    "thumbnail_state": "ready",
                    "micro_thumbnail": b"thumb",
                }
            ],
        )
    )

    assert vm.location_session.invalidated is True


def test_open_location_map_reloads_after_inactive_snapshot_was_invalidated_by_scan(tmp_path: Path) -> None:
    vm, _store, _context, _facade, _asset_service, nav_service = _make_vm(
        library_root=tmp_path,
        return_service=True,
    )
    stale = SimpleNamespace(library_relative="a.jpg", absolute_path=tmp_path / "a.jpg")
    refreshed = SimpleNamespace(library_relative="Album/new.jpg", absolute_path=tmp_path / "Album" / "new.jpg")
    serial = vm.location_session.begin_load(tmp_path)
    assert vm.location_session.accept_loaded(serial, tmp_path, [stale])
    vm.location_session.set_mode("inactive")

    payloads = []
    vm.map_assets_changed.connect(lambda loaded_assets, root: payloads.append((loaded_assets, root)))

    vm.handle_location_scan_finished(tmp_path / "Album", True)
    vm.open_location_map()
    assert nav_service.location_requests == 1
    nav_service.locationAssetsLoaded.emit(1, tmp_path, [refreshed])

    assert vm.location_session.invalidated is False
    assert vm.location_session.full_assets() == [refreshed]
    assert payloads[-1] == ([refreshed], tmp_path)


def test_open_people_dashboard_routes_to_people_view(tmp_path: Path) -> None:
    vm, store, _context, _facade, _asset_service = _make_vm(library_root=tmp_path)
    routes = []
    vm.route_requested.connect(routes.append)

    vm.open_people_dashboard()

    store.load_selection.assert_not_called()
    assert vm.static_selection.value == "People"
    assert vm.current_section.value == "people_dashboard"
    assert routes == ["people"]


def test_open_pinned_album_keeps_pinned_static_selection(tmp_path: Path) -> None:
    album = tmp_path / "Trips"
    album.mkdir()
    vm, store, context, facade, _asset_service = _make_vm(library_root=tmp_path)
    facade.open_album.return_value = SimpleNamespace(root=album)
    routes = []
    sidebar_paths = []
    vm.route_requested.connect(routes.append)
    vm.sidebar_path_requested.connect(sidebar_paths.append)

    vm.open_pinned_album(album)

    store.load_selection.assert_called_once()
    query = store.load_selection.call_args.kwargs["query"]
    assert query.album_path == "Trips"
    assert vm.static_selection.value == "Pinned"
    assert vm.current_section.value == "pinned_album"
    assert routes == ["gallery"]
    assert sidebar_paths == []


def test_open_pinned_people_query_hides_cluster_header(tmp_path: Path) -> None:
    vm, store, _context, _facade, _asset_service = _make_vm(library_root=tmp_path)
    query = AssetQuery(asset_ids=["asset-1"])
    cluster_mode = []
    routes = []
    vm.cluster_gallery_mode_changed.connect(cluster_mode.append)
    vm.route_requested.connect(routes.append)

    vm.open_pinned_people_query(query, kind="person", entity_id="person-a")

    store.load_selection.assert_called_once_with(tmp_path, query=query)
    assert vm.static_selection.value == "Pinned"
    assert vm.current_section.value == "pinned_people_gallery"
    assert cluster_mode == [False]
    assert routes == ["gallery"]
    assert vm.is_in_cluster_gallery() is False


def test_album_context_menu_state_exposes_album_semantics(tmp_path: Path) -> None:
    album = tmp_path / "Trips"
    album.mkdir()
    vm, _store, _context, facade, _asset_service = _make_vm(library_root=tmp_path)
    facade.open_album.return_value = SimpleNamespace(root=album)

    vm.open_album(album)

    context = vm.context_menu_state()
    assert context.gallery_section == "album"
    assert context.entity_kind == "album"
    assert context.entity_id == str(album)
    assert context.active_root == album
    assert context.is_recently_deleted is False


@pytest.mark.parametrize(("kind", "entity_id"), [("person", "person-a"), ("pet", "pet-a")])
def test_people_context_menu_state_exposes_identity_gallery_semantics(
    tmp_path: Path, kind: str, entity_id: str
) -> None:
    vm, _store, _context, _facade, _asset_service = _make_vm(library_root=tmp_path)

    vm.open_people_cluster_gallery(
        AssetQuery(asset_ids=["asset-1"]),
        kind=kind,
        entity_id=entity_id,
    )

    context = vm.context_menu_state()
    assert context.gallery_section == "people_cluster_gallery"
    assert context.entity_kind == kind
    assert context.entity_id == entity_id
    assert context.active_root == tmp_path
    assert context.is_cluster_gallery is True


def test_pinned_group_context_menu_state_exposes_group_gallery_semantics(tmp_path: Path) -> None:
    vm, _store, _context, _facade, _asset_service = _make_vm(library_root=tmp_path)

    vm.open_pinned_people_query(
        AssetQuery(asset_ids=["asset-1"]),
        kind="group",
        entity_id="group-a",
    )

    context = vm.context_menu_state()
    assert context.gallery_section == "pinned_people_gallery"
    assert context.entity_kind == "group"
    assert context.entity_id == "group-a"
    assert context.active_root == tmp_path
    assert context.is_cluster_gallery is True


def test_recently_deleted_context_menu_state_marks_deleted_surface(tmp_path: Path) -> None:
    library_root = tmp_path / "Library"
    deleted_root = library_root / RECENTLY_DELETED_DIR_NAME
    location_service = FakeLocationTrashService(library_root)
    location_service.deleted_root = deleted_root
    vm, _store, _context, _facade, _asset_service = _make_vm(
        library_root=library_root,
        location_trash_service=location_service,
    )

    vm.open_recently_deleted()

    menu_context = vm.context_menu_state()
    assert menu_context.gallery_section == "recently_deleted"
    assert menu_context.entity_kind is None
    assert menu_context.active_root == deleted_root
    assert menu_context.is_recently_deleted is True


def test_people_cluster_gallery_loads_query_and_returns_to_people(tmp_path: Path) -> None:
    vm, store, _context, _facade, _asset_service = _make_vm(library_root=tmp_path)
    query = AssetQuery(asset_ids=["asset-1", "asset-2"])
    routes = []
    vm.route_requested.connect(routes.append)

    vm.open_people_cluster_gallery(query)

    store.load_selection.assert_called_once_with(tmp_path, query=query)
    assert vm.static_selection.value == "People"
    assert vm.current_section.value == "people_cluster_gallery"
    assert vm.cluster_gallery_back_tooltip() == "Return to People"
    assert vm.is_in_cluster_gallery() is True

    vm.return_from_cluster_gallery()

    assert routes == ["gallery", "people"]
    assert vm.current_section.value == "people_dashboard"
    assert vm.static_selection.value == "People"
    assert vm.is_in_cluster_gallery() is False


@pytest.mark.parametrize("pinned", [False, True])
def test_annotation_only_snapshot_keeps_identity_collection_loaded(tmp_path: Path, pinned) -> None:
    people = MagicMock()
    people.library_root.return_value = tmp_path
    people.build_cluster_query.return_value = AssetQuery(asset_ids=["current", "first"])
    vm, store, *_ = _make_vm(library_root=tmp_path, people_service=people)
    opener = vm.open_pinned_people_query if pinned else vm.open_people_cluster_gallery
    opener(AssetQuery(asset_ids=["first", "current"]), kind="person", entity_id="person-a")
    store.load_selection.reset_mock()
    routes = []
    vm.route_requested.connect(routes.append)

    vm.handle_people_snapshot_committed(PeopleSnapshotEvent(
        library_root=tmp_path,
        revision=1,
        changed_asset_ids=("current",),
        changed_person_ids=("person-a",),
    ))

    store.load_selection.assert_not_called()
    assert routes == []
    # Availability refreshes still reload indexed rows, even with the same IDs.
    vm.refresh_identity_selection(AssetQuery(asset_ids=["first", "current"]))
    assert store.load_selection.call_args.kwargs["preserve_selection_anchor"] is True


def test_people_cluster_gallery_retargets_after_snapshot_redirect(tmp_path: Path) -> None:
    reset_global_repository()
    reset_people_index_coordinators()
    library_root = tmp_path / "Library"
    library_root.mkdir()
    global_repo = get_global_repository(library_root)
    global_repo.write_rows(
        [
            {"rel": "album/a.jpg", "id": "asset-a", "media_type": 0, "face_status": "done"},
            {"rel": "album/b.jpg", "id": "asset-b", "media_type": 0, "face_status": "done"},
        ]
    )
    repository = _face_repository(library_root)
    embedding_a = np.asarray([1.0, 0.0, 0.0], dtype=np.float32)
    embedding_b = np.asarray([0.0, 1.0, 0.0], dtype=np.float32)
    repository.replace_all(
        [
            FaceRecord(
                face_id="face-a",
                face_key="face-key-a",
                asset_id="asset-a",
                asset_rel="album/a.jpg",
                box_x=10,
                box_y=10,
                box_w=80,
                box_h=80,
                confidence=0.99,
                embedding=embedding_a,
                embedding_dim=3,
                thumbnail_path=None,
                person_id="person-a",
                detected_at="2024-01-01T00:00:00+00:00",
                image_width=400,
                image_height=300,
            ),
            FaceRecord(
                face_id="face-b",
                face_key="face-key-b",
                asset_id="asset-b",
                asset_rel="album/b.jpg",
                box_x=10,
                box_y=10,
                box_w=80,
                box_h=80,
                confidence=0.99,
                embedding=embedding_b,
                embedding_dim=3,
                thumbnail_path=None,
                person_id="person-b",
                detected_at="2024-01-01T00:00:01+00:00",
                image_width=400,
                image_height=300,
            ),
        ],
        [
            PersonRecord(
                person_id="person-a",
                name="Alice",
                key_face_id="face-a",
                face_count=1,
                center_embedding=embedding_a,
                created_at="2024-01-01T00:00:00+00:00",
                updated_at="2024-01-01T00:00:00+00:00",
            ),
            PersonRecord(
                person_id="person-b",
                name="Bob",
                key_face_id="face-b",
                face_count=1,
                center_embedding=embedding_b,
                created_at="2024-01-01T00:00:01+00:00",
                updated_at="2024-01-01T00:00:01+00:00",
            ),
        ],
    )
    vm, store, _context, _facade, _asset_service = _make_vm(
        library_root=library_root,
        people_service=PeopleService(library_root),
    )
    vm.open_people_cluster_gallery(
        AssetQuery(asset_ids=["asset-a"]),
        kind="person",
        entity_id="person-a",
    )
    store.load_selection.reset_mock()
    repository.merge_persons("person-a", "person-b")

    event = PeopleSnapshotEvent(
        library_root=library_root,
        revision=1,
        person_redirects={"person-a": "person-b"},
    )
    vm.handle_people_snapshot_committed(event)

    store.load_selection.assert_called_once()
    reloaded_query = store.load_selection.call_args.kwargs["query"]
    assert reloaded_query.asset_ids == ["asset-b", "asset-a"]
    assert vm.current_query.value.asset_ids == ["asset-b", "asset-a"]


def test_pinned_people_gallery_retargets_after_snapshot_redirect(tmp_path: Path) -> None:
    reset_global_repository()
    reset_people_index_coordinators()
    library_root = tmp_path / "Library"
    library_root.mkdir()
    global_repo = get_global_repository(library_root)
    global_repo.write_rows(
        [
            {"rel": "album/a.jpg", "id": "asset-a", "media_type": 0, "face_status": "done"},
            {"rel": "album/b.jpg", "id": "asset-b", "media_type": 0, "face_status": "done"},
        ]
    )
    repository = _face_repository(library_root)
    embedding_a = np.asarray([1.0, 0.0, 0.0], dtype=np.float32)
    embedding_b = np.asarray([0.0, 1.0, 0.0], dtype=np.float32)
    repository.replace_all(
        [
            FaceRecord(
                face_id="face-a",
                face_key="face-key-a",
                asset_id="asset-a",
                asset_rel="album/a.jpg",
                box_x=10,
                box_y=10,
                box_w=80,
                box_h=80,
                confidence=0.99,
                embedding=embedding_a,
                embedding_dim=3,
                thumbnail_path=None,
                person_id="person-a",
                detected_at="2024-01-01T00:00:00+00:00",
                image_width=400,
                image_height=300,
            ),
            FaceRecord(
                face_id="face-b",
                face_key="face-key-b",
                asset_id="asset-b",
                asset_rel="album/b.jpg",
                box_x=10,
                box_y=10,
                box_w=80,
                box_h=80,
                confidence=0.99,
                embedding=embedding_b,
                embedding_dim=3,
                thumbnail_path=None,
                person_id="person-b",
                detected_at="2024-01-01T00:00:01+00:00",
                image_width=400,
                image_height=300,
            ),
        ],
        [
            PersonRecord(
                person_id="person-a",
                name="Alice",
                key_face_id="face-a",
                face_count=1,
                center_embedding=embedding_a,
                created_at="2024-01-01T00:00:00+00:00",
                updated_at="2024-01-01T00:00:00+00:00",
            ),
            PersonRecord(
                person_id="person-b",
                name="Bob",
                key_face_id="face-b",
                face_count=1,
                center_embedding=embedding_b,
                created_at="2024-01-01T00:00:01+00:00",
                updated_at="2024-01-01T00:00:01+00:00",
            ),
        ],
    )
    vm, store, _context, _facade, _asset_service = _make_vm(
        library_root=library_root,
        people_service=PeopleService(library_root),
    )
    vm.open_pinned_people_query(
        AssetQuery(asset_ids=["asset-a"]),
        kind="person",
        entity_id="person-a",
    )
    store.load_selection.reset_mock()
    repository.merge_persons("person-a", "person-b")

    event = PeopleSnapshotEvent(
        library_root=library_root,
        revision=1,
        person_redirects={"person-a": "person-b"},
    )
    vm.handle_people_snapshot_committed(event)

    store.load_selection.assert_called_once()
    reloaded_query = store.load_selection.call_args.kwargs["query"]
    assert reloaded_query.asset_ids == ["asset-b", "asset-a"]
    assert vm.current_query.value.asset_ids == ["asset-b", "asset-a"]
    assert vm.current_section.value == "pinned_people_gallery"


def test_toggle_favorite_row_updates_store_via_asset_service(tmp_path: Path) -> None:
    vm, store, _context, _facade, asset_state_service = _make_vm(library_root=tmp_path)
    dto = SimpleNamespace(abs_path=tmp_path / "photo.jpg")
    store.asset_at.return_value = dto
    asset_state_service.toggle_favorite.return_value = True

    result = vm.toggle_favorite_row(3)

    assert result is True
    asset_state_service.toggle_favorite.assert_called_once_with(dto.abs_path)
    store.update_favorite_status.assert_called_once_with(3, True)


def test_rescan_current_emits_message_without_open_library() -> None:
    vm, _store, context, facade, _asset_service = _make_vm(library_root=None)
    facade.current_album = None
    messages = []
    vm.message_requested.connect(lambda text, timeout: messages.append((text, timeout)))

    vm.rescan_current()

    assert messages == [("No album is currently open.", 3000)]
    facade.scan_root_async.assert_not_called()


def test_rescan_current_uses_async_scan_for_open_album(tmp_path: Path) -> None:
    album_root = tmp_path / "Album"
    album_root.mkdir()
    vm, _store, _context, facade, _asset_service = _make_vm(library_root=tmp_path)
    facade.current_album = SimpleNamespace(root=album_root)

    vm.rescan_current()

    facade.rescan_current_async.assert_called_once_with()
    facade.scan_root_async.assert_not_called()


def test_rescan_current_retries_recognition_for_library_root(tmp_path: Path) -> None:
    vm, _store, _context, facade, _asset_service = _make_vm(library_root=tmp_path)
    facade.current_album = None

    vm.rescan_current()

    facade.scan_root_async.assert_called_once_with(
        tmp_path, include=DEFAULT_INCLUDE, exclude=DEFAULT_EXCLUDE, retry_recognition=True
    )
