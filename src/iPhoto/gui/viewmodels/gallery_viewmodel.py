"""Pure Python screen-level view model for gallery and map navigation."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import Any, Iterable, Literal, Optional

from iPhoto.application.ports import AssetStateServicePort
from iPhoto.application.services.location_asset_service import (
    geotagged_asset_from_row,
)
from iPhoto.application.contracts.runtime_entry_contract import RuntimeEntryContract
from iPhoto.config import ALL_PHOTOS_TITLE, DEFAULT_EXCLUDE, DEFAULT_INCLUDE, RECENTLY_DELETED_DIR_NAME
from iPhoto.domain.models.core import MediaType
from iPhoto.domain.models.query import AssetQuery
from iPhoto.gui.ui.menus.core import MenuContext
from iPhoto.gui.coordinators.location_selection_session import LocationSelectionSession
from iPhoto.gui.facade import AppFacade
from iPhoto.gui.services.location_trash_navigation_service import (
    LocationTrashNavigationService,
)
from iPhoto.gui.services.people_service_resolver import resolve_people_service

from .base import BaseViewModel
from .gallery_collection_store import GalleryCollectionStore
from .signal import ObservableProperty, Signal


class GalleryViewModel(BaseViewModel):
    """Own gallery, collection, and location-navigation state."""

    def __init__(
        self,
        *,
        store: GalleryCollectionStore,
        context: RuntimeEntryContract,
        facade: AppFacade,
        asset_state_service: AssetStateServicePort | None,
        location_session: LocationSelectionSession | None = None,
        location_trash_service: LocationTrashNavigationService | None = None,
    ) -> None:
        super().__init__()
        self._store = store
        self._context = context
        self._facade = facade
        self._asset_state_service = asset_state_service
        self._location_session = location_session or LocationSelectionSession()
        self._location_trash_service = location_trash_service or LocationTrashNavigationService(
            library_manager_getter=lambda: self._context.library,
        )
        self._cluster_gallery_origin: Literal["location", "people", None] = None
        self._people_cluster_kind: Literal["person", "group", "pet", None] = None
        self._people_cluster_id: str | None = None

        self.current_section = ObservableProperty("gallery")
        self.static_selection = ObservableProperty(None)
        self.selection_mode = ObservableProperty(False)
        self.active_root = ObservableProperty(context.library.root())
        self.current_query = ObservableProperty(None)
        self.current_direct_assets = ObservableProperty(None)
        self.can_return_to_map = ObservableProperty(False)

        self.route_requested = Signal()
        self.detail_requested = Signal()
        self.bind_library_requested = Signal()
        self.map_assets_changed = Signal()
        self.cluster_gallery_mode_changed = Signal()
        self.sidebar_path_requested = Signal()
        self.message_requested = Signal()

        self._location_trash_service.locationAssetsLoaded.connect(
            self._handle_location_assets_loaded
        )
        self._location_trash_service.errorRaised.connect(
            lambda message: self.message_requested.emit(message, 3000)
        )

    @property
    def location_session(self) -> LocationSelectionSession:
        return self._location_session

    def bind_asset_state_service(
        self,
        asset_state_service: AssetStateServicePort | None,
    ) -> None:
        self._asset_state_service = asset_state_service

    def open_album(self, path: Path, *, select_sidebar_path: bool = True) -> None:
        album = self._facade.open_album(path)
        active_root = album.root if album else path
        if album:
            self._context.remember_album(album.root)
            if select_sidebar_path:
                self.sidebar_path_requested.emit(album.root)
        else:
            if select_sidebar_path:
                self.sidebar_path_requested.emit(path)

        query = AssetQuery(album_path=self._album_path_for_query(active_root))
        query.include_subalbums = True
        self._clear_location_context()
        self._clear_cluster_gallery_context()
        self._load_query(
            section="album",
            static_selection=None,
            root=active_root,
            query=query,
        )

    def open_pinned_album(self, path: Path) -> None:
        album = self._facade.open_album(path)
        active_root = album.root if album else path
        if album:
            self._context.remember_album(album.root)

        query = AssetQuery(album_path=self._album_path_for_query(active_root))
        query.include_subalbums = True
        self._clear_location_context()
        self._clear_cluster_gallery_context()
        self._load_query(
            section="pinned_album",
            static_selection="Pinned",
            root=active_root,
            query=query,
        )

    def open_all_photos(self) -> None:
        root = self._context.library.root()
        if root is None:
            self.bind_library_requested.emit()
            return
        self._clear_location_context()
        self._clear_cluster_gallery_context()
        self._load_query(
            section="all_photos",
            static_selection=ALL_PHOTOS_TITLE,
            root=root,
            query=AssetQuery(),
        )

    def open_recently_deleted(self) -> None:
        root = self._context.library.root()
        if root is None:
            self.bind_library_requested.emit()
            return
        deleted_root = self._location_trash_service.prepare_recently_deleted()
        if deleted_root is None:
            return
        self._facade.open_album(deleted_root)
        self._clear_location_context()
        self._clear_cluster_gallery_context()
        self._load_query(
            section="recently_deleted",
            static_selection="Recently Deleted",
            root=deleted_root,
            query=AssetQuery(album_path=RECENTLY_DELETED_DIR_NAME),
        )

    def open_filtered_collection(
        self,
        title: str,
        *,
        is_favorite: bool | None = None,
        media_types: list[MediaType] | None = None,
    ) -> None:
        root = self._context.library.root()
        if root is None:
            self.bind_library_requested.emit()
            return
        query = AssetQuery()
        if is_favorite:
            query.is_favorite = True
        if media_types:
            query.media_types = list(media_types)
        self._clear_location_context()
        self._clear_cluster_gallery_context()
        self._load_query(
            section=title.casefold().replace(" ", "_"),
            static_selection=title,
            root=root,
            query=query,
        )

    def open_albums_dashboard(self) -> None:
        root = self._context.library.root()
        self._clear_location_context()
        self._clear_cluster_gallery_context()
        self.current_section.value = "dashboard"
        self.static_selection.value = "Albums"
        self.active_root.value = root
        self.current_query.value = None
        self.current_direct_assets.value = None
        self.can_return_to_map.value = False
        self.route_requested.emit("albums_dashboard")

    def open_people_dashboard(self) -> None:
        root = self._context.library.root()
        self._clear_location_context()
        self._clear_cluster_gallery_context()
        self.current_section.value = "people_dashboard"
        self.static_selection.value = "People"
        self.active_root.value = root
        self.current_query.value = None
        self.current_direct_assets.value = None
        self.can_return_to_map.value = False
        self.route_requested.emit("people")

    def open_location_map(self) -> None:
        root = self._context.library.root()
        if root is None:
            self.bind_library_requested.emit()
            return
        self.current_section.value = "location_map"
        self.static_selection.value = "Location"
        self.active_root.value = root
        self.current_query.value = None
        self.current_direct_assets.value = None
        self.can_return_to_map.value = False
        self._clear_cluster_gallery_context()
        self._location_session.set_mode("map")
        has_snapshot = (
            self._location_session.root == root
            and self._location_session.has_snapshot
            and not self._location_session.invalidated
        )
        # Submit the session's GPS query before constructing the map surface.
        if not has_snapshot:
            self._request_location_assets(root)
        self.route_requested.emit("map")
        if has_snapshot:
            self.map_assets_changed.emit(self._location_session.full_assets(), root)

    def open_location_asset(self, rel: str) -> None:
        root = self._context.library.root()
        if root is None:
            self.bind_library_requested.emit()
            return
        if (
            self._location_session.root != root
            or not self._location_session.has_snapshot
            or self._location_session.invalidated
        ):
            return
        asset = self._location_session.resolve_asset(rel)
        if asset is None:
            return
        self.open_cluster_gallery([asset])

    def open_cluster_gallery(self, assets: list[Any]) -> None:
        root = self._context.library.root()
        if root is None:
            self.bind_library_requested.emit()
            return
        self._cluster_gallery_origin = "location"
        self.current_section.value = "cluster_gallery"
        self.static_selection.value = "Location"
        self.active_root.value = root
        self.current_query.value = None
        self.current_direct_assets.value = list(assets)
        self.can_return_to_map.value = True
        self._location_session.set_mode("cluster_gallery")
        self._store.load_selection(root, direct_assets=assets, library_root=root)
        self.cluster_gallery_mode_changed.emit(True)
        self.route_requested.emit("gallery")

    def open_people_cluster_gallery(
        self,
        query: AssetQuery,
        *,
        kind: Literal["person", "group", "pet", None] = None,
        entity_id: str | None = None,
    ) -> None:
        root = self._context.library.root()
        if root is None:
            self.bind_library_requested.emit()
            return
        self._cluster_gallery_origin = "people"
        self._people_cluster_kind = kind
        self._people_cluster_id = entity_id if entity_id else None
        self._location_session.set_mode("inactive")
        self.current_section.value = "people_cluster_gallery"
        self.static_selection.value = "People"
        self.active_root.value = root
        self.can_return_to_map.value = True
        self._load_identity_gallery_selection(root, query)
        self.cluster_gallery_mode_changed.emit(True)
        self.route_requested.emit("gallery")

    def open_pinned_people_query(
        self,
        query: AssetQuery,
        *,
        kind: Literal["person", "group", "pet", None] = None,
        entity_id: str | None = None,
    ) -> None:
        root = self._context.library.root()
        if root is None:
            self.bind_library_requested.emit()
            return
        self._clear_location_context()
        self._clear_cluster_gallery_context()
        self._people_cluster_kind = kind
        self._people_cluster_id = entity_id if entity_id else None
        self.current_section.value = "pinned_people_gallery"
        self.static_selection.value = "Pinned"
        self.active_root.value = root
        self.can_return_to_map.value = False
        self._load_identity_gallery_selection(root, query)
        self.cluster_gallery_mode_changed.emit(False)
        self.route_requested.emit("gallery")

    def active_identity_selection(self):
        if self.current_section.value not in {"people_cluster_gallery", "pinned_people_gallery"}:
            return None
        if self._people_cluster_kind and self._people_cluster_id:
            return self._people_cluster_kind, self._people_cluster_id
        return None

    def refresh_identity_selection(self, query: AssetQuery) -> None:
        root = self._context.library.root()
        if root is None or self.active_identity_selection() is None:
            return
        if not query.asset_ids and self.current_section.value != "pinned_people_gallery":
            self.return_from_cluster_gallery()
            return
        self._load_identity_gallery_selection(root, query, preserve_selection_anchor=True)

    def _load_identity_gallery_selection(
        self,
        root: Path,
        query: AssetQuery,
        *,
        preserve_selection_anchor: bool = False,
    ) -> None:
        load_options = {"preserve_selection_anchor": True} if preserve_selection_anchor else {}
        if query.asset_ids:
            self.current_query.value = query
            self.current_direct_assets.value = None
            self._store.load_selection(root, query=query, **load_options)
            return

        # AssetQuery treats an empty ID list as unrestricted.
        self.current_query.value = None
        self.current_direct_assets.value = []
        self._store.load_selection(root, direct_assets=[], library_root=root, **load_options)

    def return_from_cluster_gallery(self) -> None:
        if self._cluster_gallery_origin == "location" or (
            self._cluster_gallery_origin is None
            and self._location_session.mode == "cluster_gallery"
        ):
            self.cluster_gallery_mode_changed.emit(False)
            self.open_location_map()
            return
        if self._cluster_gallery_origin == "people":
            self.cluster_gallery_mode_changed.emit(False)
            self._clear_cluster_gallery_context()
            self.open_people_dashboard()

    def handle_people_snapshot_committed(self, event: object) -> None:
        is_pinned = self.current_section.value == "pinned_people_gallery"
        if self._cluster_gallery_origin != "people" and not is_pinned:
            return
        if (
            self._people_cluster_kind not in {"person", "group", "pet"}
            or not self._people_cluster_id
        ):
            return
        root = self._context.library.root()
        if root is None:
            return
        if getattr(event, "library_root", None) != root:
            return

        current_id = self._people_cluster_id
        current_query = self.current_query.value

        if self._people_cluster_kind == "person":
            redirects = getattr(event, "person_redirects", {}) or {}
            changed_ids = set(getattr(event, "changed_person_ids", ()) or ())
        elif self._people_cluster_kind == "group":
            redirects = getattr(event, "group_redirects", {}) or {}
            changed_ids = set(getattr(event, "changed_group_ids", ()) or ())
        else:
            redirects = getattr(event, "pet_redirects", {}) or {}
            changed_ids = set(getattr(event, "changed_pet_ids", ()) or ())

        changed_asset_ids = set(getattr(event, "changed_asset_ids", ()) or ())
        asset_ids = getattr(current_query, "asset_ids", ()) if current_query is not None else ()
        affected = (
            current_id in changed_ids
            or current_id in redirects
            or bool(changed_asset_ids and asset_ids and changed_asset_ids.intersection(asset_ids))
        )
        if not affected:
            return

        current_id = redirects.get(current_id, current_id)

        if not current_id:
            self.return_from_cluster_gallery()
            return

        if self._people_cluster_kind == "person":
            service = resolve_people_service(
                self._context.library,
                library_root=root,
            )
            if service is None:
                return
            query = service.build_cluster_query(current_id)
        elif self._people_cluster_kind == "group":
            service = resolve_people_service(
                self._context.library,
                library_root=root,
            )
            if service is None:
                return
            query = service.build_group_query(current_id)
        else:
            pet_service = getattr(self._context.library, "pet_service", None)
            session = getattr(self._context, "library_session", None)
            if session is not None:
                pet_service = getattr(session, "pets", pet_service)
            if pet_service is None:
                return
            query = pet_service.build_pet_query(current_id)

        if not query.asset_ids and not is_pinned:
            self.return_from_cluster_gallery()
            return

        self._people_cluster_id = current_id
        # Recognition edits can change names, crops and counts without changing
        # the media collection. Availability refreshes have their own entry point.
        if current_query is not None and (
            set(query.asset_ids) == set(current_query.asset_ids)
            and replace(query, asset_ids=[]) == replace(current_query, asset_ids=[])
        ):
            return
        if not query.asset_ids and self.current_direct_assets.value == []:
            return
        self._load_identity_gallery_selection(root, query, preserve_selection_anchor=True)

    def return_to_map_from_cluster_gallery(self) -> None:
        self.return_from_cluster_gallery()

    def handle_location_scan_batch(self, batch: object) -> None:
        """Consume ready-only scan batches for the Location/Map snapshot."""

        scan_root = getattr(batch, "root", None)
        rows = getattr(batch, "rows", None)
        if scan_root is None or not rows:
            return
        self._handle_location_scan_rows(Path(scan_root), list(rows))

    def _handle_location_scan_rows(self, scan_root: Path, rows: list[dict]) -> None:
        root = self._context.library.root()
        if root is None or not self._scan_root_matches_location_context(scan_root, root):
            return
        if self._location_session.mode == "inactive":
            if self._location_session.root == root and self._location_session.has_snapshot:
                self._location_session.invalidate()
            return

        changed = False
        for row in rows:
            asset = self._location_asset_from_row(row, root)
            if asset is not None:
                changed = self._location_session.upsert_asset(asset) or changed
                continue
            rel = row.get("rel") if isinstance(row, dict) else None
            if isinstance(rel, str) and rel:
                changed = self._location_session.remove_asset(rel) or changed

        if changed and self._location_session.mode == "map":
            self.map_assets_changed.emit(self._location_session.full_assets(), root)

    def handle_location_scan_finished(self, scan_root: Path, success: bool) -> None:
        if not success:
            return
        root = self._context.library.root()
        if root is None or not self._scan_root_matches_location_context(scan_root, root):
            return
        if self._location_session.mode == "inactive":
            if self._location_session.root == root and self._location_session.has_snapshot:
                self._location_session.invalidate()
            return

        self._request_location_assets(root)

    def _request_location_assets(self, root: Path) -> None:
        request = self._location_trash_service.request_location_assets()
        if request is None:
            return
        serial, request_root = request
        if request_root != root:
            root = request_root
        self._location_session.begin_load_with_serial(root, serial)

    def _location_asset_from_row(self, row: object, root: Path):
        location_service = getattr(self._context.library, "location_service", None)
        asset_from_row = getattr(location_service, "asset_from_row", None)
        if callable(asset_from_row):
            return asset_from_row(row)
        return geotagged_asset_from_row(root, row)

    def _handle_location_assets_loaded(
        self,
        serial: int,
        root: Path,
        assets: list,
    ) -> None:
        if self._context.library.root() != root:
            return
        if not self._location_session.accept_loaded(serial, root, list(assets)):
            return
        if self._location_session.mode == "map":
            self.map_assets_changed.emit(self._location_session.full_assets(), root)

    def handle_album_renamed(self, old_path: Path, new_path: Path) -> None:
        if self.current_section.value not in {"album", "pinned_album"}:
            return
        active_root = self.active_root.value
        if active_root is None:
            return
        retargeted_path = self._retarget_renamed_path(active_root, old_path, new_path)
        if retargeted_path is None:
            return

        section = self.current_section.value
        static_selection = self.static_selection.value
        album = self._facade.open_album(retargeted_path)
        retargeted_root = album.root if album else retargeted_path
        if album:
            self._context.remember_album(album.root)

        query = AssetQuery(album_path=self._album_path_for_query(retargeted_root))
        query.include_subalbums = True
        self._load_query(
            section=section,
            static_selection=static_selection,
            root=retargeted_root,
            query=query,
        )

    def on_library_tree_updated(self) -> bool:
        self._location_session.invalidate()
        if self.is_location_context_active():
            return False
        self._store.reload_current_selection()
        return True

    def set_selection_mode(self, enabled: bool) -> None:
        self.selection_mode.value = bool(enabled)

    def invalidate_location_session(self) -> None:
        self._location_session.invalidate()

    def is_location_context_active(self) -> bool:
        return self._location_session.mode != "inactive"

    def is_in_cluster_gallery(self) -> bool:
        return self._cluster_gallery_origin is not None or self._location_session.mode == "cluster_gallery"

    def cluster_gallery_back_tooltip(self) -> str:
        if self._cluster_gallery_origin == "people":
            return "Return to People"
        return "Return to Map"

    def open_row(self, row: int) -> None:
        if row < 0:
            return
        self.detail_requested.emit(row)

    def rescan_current(self) -> None:
        if self._facade.current_album is not None:
            self._facade.rescan_current_async()
            return

        library_root = self._context.library.root()
        if library_root is None:
            self.message_requested.emit("No album is currently open.", 3000)
            return

        self._facade.scan_root_async(
            library_root,
            include=DEFAULT_INCLUDE,
            exclude=DEFAULT_EXCLUDE,
            retry_recognition=True,
        )

    def path_for_row(self, row: int) -> Optional[Path]:
        dto = self._store.asset_at(row)
        if dto is None:
            ensure_row_loaded = getattr(self._store, "ensure_row_loaded", None)
            if callable(ensure_row_loaded):
                ensure_row_loaded(row)
                dto = self._store.asset_at(row)
        return dto.abs_path if dto is not None else None

    def paths_for_rows(self, rows: Iterable[int]) -> list[Path]:
        seen: set[Path] = set()
        paths: list[Path] = []
        for row in rows:
            path = self.path_for_row(row)
            if path is None or path in seen:
                continue
            seen.add(path)
            paths.append(path)
        return paths

    def items_for_rows(self, rows: Iterable[int]) -> list:
        items: list = []
        seen_rows: set[int] = set()
        for row in rows:
            if row in seen_rows or row < 0:
                continue
            seen_rows.add(row)
            dto = self._store.asset_at(row)
            if dto is None:
                ensure_row_loaded = getattr(self._store, "ensure_row_loaded", None)
                if callable(ensure_row_loaded):
                    ensure_row_loaded(row)
                    dto = self._store.asset_at(row)
            if dto is not None:
                items.append(dto)
        return items

    def context_menu_state(self) -> MenuContext:
        section = self.current_section.value
        entity_kind: str | None = None
        entity_id: str | None = None
        if section in {"album", "pinned_album"} and self.active_root.value is not None:
            entity_kind = "album"
            entity_id = str(self.active_root.value)
        elif section in {"people_cluster_gallery", "pinned_people_gallery"}:
            if self._people_cluster_kind in {"person", "group", "pet"}:
                entity_kind = self._people_cluster_kind
                entity_id = self._people_cluster_id

        return MenuContext(
            surface="gallery",
            selection_kind="empty",
            gallery_section=section,
            entity_kind=entity_kind,
            entity_id=entity_id,
            active_root=self.active_root.value,
            is_recently_deleted=section == "recently_deleted",
            is_cluster_gallery=section in {
                "cluster_gallery",
                "people_cluster_gallery",
                "pinned_people_gallery",
            },
        )

    def toggle_favorite_row(self, row: int) -> Optional[bool]:
        path = self.path_for_row(row)
        if path is None or self._asset_state_service is None:
            return None
        new_state = self._asset_state_service.toggle_favorite(path)
        self._store.update_favorite_status(row, new_state)
        return new_state

    def _load_query(
        self,
        *,
        section: str,
        static_selection: str | None,
        root: Path,
        query: AssetQuery,
    ) -> None:
        self.current_section.value = section
        self.static_selection.value = static_selection
        self.active_root.value = root
        self.current_query.value = query
        self.current_direct_assets.value = None
        self.can_return_to_map.value = False
        self._store.load_selection(root, query=query)
        self.cluster_gallery_mode_changed.emit(False)
        self.route_requested.emit("gallery")

    def _clear_location_context(self) -> None:
        self._location_session.set_mode("inactive")
        self.can_return_to_map.value = False

    def _clear_cluster_gallery_context(self) -> None:
        self._cluster_gallery_origin = None
        self._people_cluster_kind = None
        self._people_cluster_id = None

    def _album_path_for_query(self, path: Path) -> Optional[str]:
        library_root = self._context.library.root()
        if library_root is None:
            return path.name
        try:
            rel = path.resolve().relative_to(library_root.resolve())
        except (OSError, ValueError):
            try:
                rel = path.relative_to(library_root)
            except ValueError:
                return path.name
        rel_str = rel.as_posix()
        if rel_str in ("", "."):
            return None
        return rel_str

    def _scan_root_matches_location_context(self, scan_root: Path, root: Path) -> bool:
        try:
            scan_root_resolved = scan_root.resolve()
            root_resolved = root.resolve()
        except OSError:
            return False
        return (
            scan_root_resolved == root_resolved
            or root_resolved in scan_root_resolved.parents
        )

    def _paths_equal(self, first: Path, second: Path) -> bool:
        if first == second:
            return True
        try:
            return first.resolve() == second.resolve()
        except OSError:
            return False

    def _retarget_renamed_path(
        self,
        active_root: Path,
        old_path: Path,
        new_path: Path,
    ) -> Path | None:
        if self._paths_equal(active_root, old_path):
            return new_path

        for use_resolve in (True, False):
            try:
                active_candidate = active_root.resolve() if use_resolve else active_root
                old_candidate = old_path.resolve() if use_resolve else old_path
                rel = active_candidate.relative_to(old_candidate)
            except (OSError, ValueError):
                continue
            if rel.as_posix() in ("", "."):
                return new_path
            return new_path / rel
        return None
