"""Coordinator that binds sidebar and map widgets to GalleryViewModel."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, Optional

from PySide6.QtCore import QObject, QTimer, QThreadPool, Signal, Qt

from iPhoto.application.contracts.runtime_entry_contract import RuntimeEntryContract
from iPhoto.config import ALL_PHOTOS_TITLE
from iPhoto.gui.services.pinned_items_service import PinnedItemsService, PinnedSidebarItem
from iPhoto.gui.services.people_service_resolver import resolve_people_service
from iPhoto.gui.coordinators.view_router import ViewRouter
from iPhoto.gui.facade import AppFacade
from iPhoto.gui.ui.widgets import dialogs
from iPhoto.gui.i18n import tr
from iPhoto.domain.models.query import AssetQuery
from iPhoto.gui.ui.tasks.identity_availability_worker import (
    IdentityAvailabilitySignals, IdentityAvailabilityWorker,
)
from iPhoto.gui.ui.widgets.album_sidebar import AlbumSidebar
from iPhoto.gui.viewmodels.gallery_viewmodel import GalleryViewModel

if TYPE_CHECKING:
    from iPhoto.gui.coordinators.contracts import DetailNavigationPort


class NavigationCoordinator(QObject):
    """Thin binder around gallery navigation and location flows."""

    bindLibraryRequested = Signal()
    _identityAssetsChanged = Signal(object)
    _logger = logging.getLogger(__name__)

    def __init__(
        self,
        sidebar: AlbumSidebar,
        router: ViewRouter,
        gallery_vm: GalleryViewModel,
        context: RuntimeEntryContract,
        facade: AppFacade,
        pinned_items_service: PinnedItemsService | None = None,
    ) -> None:
        super().__init__()
        self._sidebar = sidebar
        self._router = router
        self._gallery_vm = gallery_vm
        self._context = context
        self._facade = facade
        self._pinned_items_service = pinned_items_service

        self._detail_navigation: DetailNavigationPort | None = None

        self._suppress_tree_refresh = False
        self._tree_refresh_suppression_reason: Optional[Literal["edit", "operation"]] = None
        self._pending_navigation: tuple[str, tuple[Any, ...]] | None = None
        self._navigation_flush_scheduled = False
        self._pin_check_serial = 0
        self._identity_refresh_serial = 0
        self._pin_check_pool = QThreadPool(self)
        self._pin_check_pool.setMaxThreadCount(1)
        self._identity_refresh_pool = QThreadPool(self)
        self._identity_refresh_pool.setMaxThreadCount(1)
        self._pin_check_signals = IdentityAvailabilitySignals(self)
        self._pin_check_signals.finished.connect(self._handle_pin_availability)
        self._identity_queries = None
        self._is_shutting_down = False
        self._identityAssetsChanged.connect(
            self._handle_identity_assets_changed, Qt.ConnectionType.QueuedConnection
        )

        self._connect_signals()

    def set_detail_navigation_port(self, detail: DetailNavigationPort) -> None:
        """Bind the narrow Detail port used by Gallery navigation."""
        self._detail_navigation = detail

    def _connect_signals(self) -> None:
        self._sidebar.albumSelected.connect(
            lambda path: self._schedule_navigation("album", path)
        )
        self._sidebar.pinnedItemSelected.connect(
            lambda pinned_item: self._schedule_navigation("pinned_item", pinned_item)
        )
        self._sidebar.allPhotosSelected.connect(
            lambda: self._schedule_navigation("all_photos")
        )
        self._sidebar.staticNodeSelected.connect(
            lambda name: self._schedule_navigation("static_node", name)
        )
        self._sidebar.bindLibraryRequested.connect(self._handle_bind_library)

        self._gallery_vm.route_requested.connect(self._handle_route_requested)
        self._gallery_vm.detail_requested.connect(self._handle_detail_requested)
        self._gallery_vm.bind_library_requested.connect(self._handle_bind_library)
        self._gallery_vm.map_assets_changed.connect(self._handle_map_assets_changed)
        self._gallery_vm.cluster_gallery_mode_changed.connect(self._handle_cluster_gallery_mode_changed)
        self._gallery_vm.sidebar_path_requested.connect(self._sidebar.select_path)

    def open_album(self, path: Path) -> None:
        if self._should_treat_as_refresh(path):
            return
        self._reset_playback()
        self._gallery_vm.open_album(path)

    def open_pinned_item(self, pinned_item: PinnedSidebarItem) -> None:
        self._reset_playback()
        library_root = self._context.library.root()
        if pinned_item.kind == "album":
            target = Path(pinned_item.item_id)
            if not target.exists():
                self._handle_missing_pinned_item(
                    pinned_item,
                    library_root=library_root,
                    message=f"Pinned album '{pinned_item.label or target.name}' is no longer available and will be removed from the sidebar.",
                )
                return
            self._gallery_vm.open_pinned_album(target)
            return

        if library_root is None:
            self.bindLibraryRequested.emit()
            return

        queries = self._recognition_queries(library_root)
        if queries is not None:
            self.bind_identity_queries(queries)
            self._check_pinned_identity(pinned_item, queries, "open")
            return

        if pinned_item.kind == "pet":
            session = self._context.library_session
            if session is None:
                pet_service = self._context.library.pet_service
            else:
                pet_service = session.pets if session.library_root == library_root else None
            if pet_service is None:
                self._logger.warning(
                    "Pinned pet '%s' requested without an active Pet service",
                    pinned_item.item_id,
                )
                return
            try:
                query = pet_service.build_pet_query(pinned_item.item_id)
                entity_exists = bool(query.asset_ids) or pet_service.has_pet_identity(
                    pinned_item.item_id
                )
            except Exception:
                self._logger.warning(
                    "Failed to open pinned pet '%s' (%s)",
                    pinned_item.label,
                    pinned_item.item_id,
                    exc_info=True,
                )
                return
            if not entity_exists:
                self._handle_missing_pinned_item(
                    pinned_item,
                    library_root=library_root,
                    message=f"Pinned pet '{pinned_item.label}' is no longer available and will be removed from the sidebar.",
                )
                return
            self._gallery_vm.open_pinned_people_query(
                query,
                kind="pet",
                entity_id=pinned_item.item_id,
            )
            return

        people_service = resolve_people_service(
            self._context.library,
            library_root=library_root,
        )
        if people_service is None:
            self._logger.warning(
                "Pinned %s '%s' requested without an active People service",
                pinned_item.kind,
                pinned_item.item_id,
            )
            return
        if pinned_item.kind == "person":
            try:
                query = people_service.build_cluster_query(pinned_item.item_id)
                entity_exists = people_service.has_cluster(pinned_item.item_id)
            except Exception:
                self._logger.warning(
                    "Failed to open pinned person '%s' (%s)",
                    pinned_item.label,
                    pinned_item.item_id,
                    exc_info=True,
                )
                return
            if not query.asset_ids and not entity_exists:
                self._handle_missing_pinned_item(
                    pinned_item,
                    library_root=library_root,
                    message=f"Pinned person '{pinned_item.label}' is no longer available and will be removed from the sidebar.",
                )
                return
            self._gallery_vm.open_pinned_people_query(
                query,
                kind="person",
                entity_id=pinned_item.item_id,
            )
            return

        if pinned_item.kind == "group":
            try:
                query = people_service.build_group_query(pinned_item.item_id)
                entity_exists = people_service.has_group(pinned_item.item_id)
            except Exception:
                self._logger.warning(
                    "Failed to open pinned group '%s' (%s)",
                    pinned_item.label,
                    pinned_item.item_id,
                    exc_info=True,
                )
                return
            if not query.asset_ids and not entity_exists:
                self._handle_missing_pinned_item(
                    pinned_item,
                    library_root=library_root,
                    message=f"Pinned group '{pinned_item.label}' is no longer available and will be removed from the sidebar.",
                )
                return
            self._gallery_vm.open_pinned_people_query(
                query,
                kind="group",
                entity_id=pinned_item.item_id,
            )

    def bind_identity_queries(self, queries) -> None:
        if self._identity_queries is queries:
            return
        self.cancel_pending_identity_navigation()
        unsubscribe = getattr(self._identity_queries, "unsubscribe_assets_changed", None)
        if callable(unsubscribe):
            unsubscribe(self._identityAssetsChanged.emit)
        self._identity_queries = None if self._is_shutting_down else queries
        subscribe = getattr(self._identity_queries, "subscribe_assets_changed", None)
        if callable(subscribe):
            subscribe(self._identityAssetsChanged.emit)

    def shutdown(self) -> None:
        self._is_shutting_down = True
        self.cancel_pending_identity_navigation()
        self.bind_identity_queries(None)

    def _handle_identity_assets_changed(self, queries) -> None:
        if self._is_shutting_down or queries is not self._identity_queries:
            return
        if queries is self._recognition_queries(self._context.library.root()):
            self.refresh_active_identity(queries)

    def _recognition_queries(self, root):
        session = getattr(self._context, "library_session", None)
        if session is None or getattr(session, "library_root", None) != root:
            return None
        try:
            queries = getattr(session, "recognition_queries", None)
        except RuntimeError:
            return None
        return (
            queries if callable(getattr(queries, "validate_identity_availability", None)) else None
        )

    def _check_pinned_identity(self, item, queries, phase):
        if self._is_shutting_down:
            return
        if phase == "refresh":
            self._identity_refresh_serial += 1
            serial = self._identity_refresh_serial
            pool = self._identity_refresh_pool
        else:
            self._pin_check_serial += 1
            serial = self._pin_check_serial
            pool = self._pin_check_pool
        pool.clear()
        pool.start(
            IdentityAvailabilityWorker(
                serial,
                (item, queries, phase),
                self._pin_check_signals,
            )
        )

    def refresh_active_identity(self, queries) -> None:
        getter = getattr(self._gallery_vm, "active_identity_selection", None)
        selection = getter() if callable(getter) else None
        if not isinstance(selection, tuple) or len(selection) != 2:
            return
        kind, entity_id = selection
        self._check_pinned_identity(PinnedSidebarItem(kind, entity_id, ""), queries, "refresh")

    def _handle_pin_availability(self, serial, context, result) -> None:
        if self._is_shutting_down:
            return
        item, queries, phase = context
        expected = self._identity_refresh_serial if phase == "refresh" else self._pin_check_serial
        root = self._context.library.root()
        if serial != expected or queries is not self._recognition_queries(root):
            return
        if result is None:
            if phase != "refresh":
                dialogs.show_warning(
                    self._sidebar,
                    tr(
                        "PinnedItems",
                        "This pinned item's photos could not be checked. Please try again.",
                    ),
                )
            return
        if result.library_root != root:
            return
        if result.recognition_revision != queries.revision:
            self._check_pinned_identity(item, queries, phase)
            return
        if phase == "refresh":
            if self._gallery_vm.active_identity_selection() != (item.kind, item.item_id):
                return
            if result.state != "unknown":
                self._gallery_vm.refresh_identity_selection(
                    AssetQuery(asset_ids=list(result.asset_ids))
                )
            return
        if (
            self._pinned_items_service is not None
            and self._pinned_items_service.is_pinned(
                kind=item.kind,
                item_id=item.item_id,
                library_root=root,
            )
            is False
        ):
            return
        if result.state == "unknown":
            dialogs.show_warning(
                self._sidebar,
                tr(
                    "PinnedItems",
                    "This pinned item's photos could not be checked. Please try again.",
                ),
                title=tr("PinnedItems", "Unable to Check Photos"),
            )
            return
        if result.state == "available" or phase == "keep":
            self._gallery_vm.open_pinned_people_query(
                AssetQuery(asset_ids=list(result.asset_ids)),
                kind=item.kind,
                entity_id=item.item_id,
            )
            return
        if phase == "unpin":
            if self._pinned_items_service is not None:
                self._pinned_items_service.unpin(
                    kind=item.kind, item_id=item.item_id, library_root=root
                )
            return
        from iPhoto.gui.ui.widgets.people_dashboard_dialogs import MergeConfirmDialog

        remove = MergeConfirmDialog.confirm_action(
            item_count=1,
            parent=self._sidebar,
            title_text=tr("PinnedItems", "Remove Empty Pin?"),
            body_text=tr(
                "PinnedItems",
                'No photos are currently available for "{name}". Remove this pin from the sidebar?',
            ).format(name=item.label),
            confirm_text=tr("PinnedItems", "Remove Pin"),
            cancel_text=tr("PinnedItems", "Keep Pin"),
            default_to_cancel=True,
        )
        self._check_pinned_identity(item, queries, "unpin" if remove else "keep")

    def _handle_missing_pinned_item(
        self,
        pinned_item: PinnedSidebarItem,
        *,
        library_root: Path | None,
        message: str,
    ) -> None:
        if pinned_item.kind != "album":
            dialogs.show_warning(
                self._sidebar,
                tr("PinnedItems", "This pinned item's photos could not be checked. Please try again."),
                title=tr("PinnedItems", "Unable to Check Photos"),
            )
            return
        dialogs.show_warning(self._sidebar, message)
        if self._pinned_items_service is None:
            return
        if pinned_item.kind == "album":
            self._pinned_items_service.prune_missing_album(
                Path(pinned_item.item_id),
                library_root=library_root,
            )
            return
        self._pinned_items_service.prune_missing_entity(
            kind=pinned_item.kind,
            item_id=pinned_item.item_id,
            library_root=library_root,
        )

    def _schedule_navigation(self, kind: str, *args: Any) -> None:
        self.cancel_pending_identity_navigation()
        self._pending_navigation = (kind, args)
        if self._navigation_flush_scheduled:
            return
        self._navigation_flush_scheduled = True
        QTimer.singleShot(0, self._flush_scheduled_navigation)

    def cancel_pending_identity_navigation(self) -> None:
        self._pin_check_serial += 1
        self._identity_refresh_serial += 1
        self._pin_check_pool.clear()
        self._identity_refresh_pool.clear()

    def _flush_scheduled_navigation(self) -> None:
        pending = self._pending_navigation
        self._pending_navigation = None
        self._navigation_flush_scheduled = False
        if pending is None:
            return

        kind, args = pending
        if kind == "album":
            self.open_album(args[0])
        elif kind == "pinned_item":
            self.open_pinned_item(args[0])
        elif kind == "all_photos":
            self.open_all_photos()
        elif kind == "static_node":
            self._handle_static_node(args[0])
        else:
            self._logger.warning("Ignoring unknown queued navigation kind %r", kind)

    def open_all_photos(self) -> None:
        self._logger.info("open_all_photos: begin")
        self._reset_playback()
        self._logger.info("open_all_photos: reset_done")
        self._gallery_vm.open_all_photos()
        self._logger.info("open_all_photos: gallery_vm_done")

    def open_recently_deleted(self) -> None:
        self._reset_playback()
        self._gallery_vm.open_recently_deleted()

    def open_location_view(self) -> None:
        self._reset_playback()
        self._gallery_vm.open_location_map()

    def open_people_view(self) -> None:
        self._reset_playback()
        self._gallery_vm.open_people_dashboard()

    def open_cluster_gallery(self, assets: list) -> None:
        self._reset_playback()
        self._gallery_vm.open_cluster_gallery(assets)

    def open_people_cluster_gallery(self, query) -> None:
        self._reset_playback()
        self._gallery_vm.open_people_cluster_gallery(query)

    def return_from_cluster_gallery(self) -> None:
        self._gallery_vm.return_from_cluster_gallery()

    def return_to_map_from_cluster_gallery(self) -> None:
        self.return_from_cluster_gallery()

    def open_location_asset(self, rel: str) -> None:
        self._gallery_vm.open_location_asset(rel)

    def _handle_static_node(self, name: str) -> None:
        normalized = name.casefold()
        if normalized == "all photos":
            self.open_all_photos()
        elif normalized == "recently deleted":
            self.open_recently_deleted()
        elif normalized == "albums":
            self._reset_playback()
            self._gallery_vm.open_albums_dashboard()
        elif normalized == "favorites":
            self._reset_playback()
            self._gallery_vm.open_filtered_collection(name, is_favorite=True)
        elif normalized == "videos":
            from iPhoto.domain.models.core import MediaType

            self._reset_playback()
            self._gallery_vm.open_filtered_collection(name, media_types=[MediaType.VIDEO])
        elif normalized == "live photos":
            from iPhoto.domain.models.core import MediaType

            self._reset_playback()
            self._gallery_vm.open_filtered_collection(name, media_types=[MediaType.LIVE_PHOTO])
        elif normalized == "people":
            self.open_people_view()
        elif normalized == "location":
            self.open_location_view()

    def _handle_route_requested(self, view: str) -> None:
        if view == "gallery":
            self._router.show_gallery()
        elif view == "map":
            self._router.show_map()
        elif view == "people":
            self._router.show_people()
        elif view == "albums_dashboard":
            self._router.show_albums_dashboard()
        elif view == "detail":
            self._router.show_detail()

    def _handle_detail_requested(self, row: int) -> None:
        if self._detail_navigation is not None:
            self._detail_navigation.play_asset(row)

    def _handle_map_assets_changed(self, assets: list, root: Path) -> None:
        map_view = self._router.map_view()
        if map_view is not None:
            map_view.set_assets(assets, root)

    def _handle_cluster_gallery_mode_changed(self, enabled: bool) -> None:
        gallery_page = self._router.gallery_page()
        if gallery_page is not None:
            gallery_page.set_cluster_gallery_mode(
                bool(enabled),
                back_tooltip=self._gallery_vm.cluster_gallery_back_tooltip(),
            )

    def _handle_bind_library(self) -> None:
        self.bindLibraryRequested.emit()

    def _should_treat_as_refresh(self, path: Path) -> bool:
        static_selection = self._gallery_vm.static_selection.value
        if static_selection is not None:
            return False
        if self._facade.current_album and self._facade.current_album.root.resolve() == path.resolve():
            return self._router.is_gallery_view_active()
        return False

    def _reset_playback(self) -> None:
        if self._detail_navigation is not None:
            self._detail_navigation.reset_for_gallery()

    def suppress_tree_refresh_for_edit(self) -> None:
        self._suppress_tree_refresh = True
        self._tree_refresh_suppression_reason = "edit"

    def should_suppress_tree_refresh(self) -> bool:
        return self._suppress_tree_refresh

    def release_tree_refresh_suppression_if_edit(self) -> None:
        if self._tree_refresh_suppression_reason == "edit":
            self._suppress_tree_refresh = False
            self._tree_refresh_suppression_reason = None

    def clear_tree_refresh_suppression(self) -> None:
        self._suppress_tree_refresh = False
        self._tree_refresh_suppression_reason = None

    def invalidate_location_session(self) -> None:
        self._gallery_vm.invalidate_location_session()

    def is_location_context_active(self) -> bool:
        return self._gallery_vm.is_location_context_active()

    def is_in_cluster_gallery(self) -> bool:
        return self._gallery_vm.is_in_cluster_gallery()

    def suspend_library_watcher(self, duration: int = 250) -> None:
        manager = self._context.library
        manager.pause_watcher()
        QTimer.singleShot(duration, manager.resume_watcher)

    def pause_library_watcher(self) -> None:
        self._context.library.pause_watcher()

    def resume_library_watcher(self) -> None:
        self._context.library.resume_watcher()

    def static_selection(self) -> Optional[str]:
        return self._gallery_vm.static_selection.value

    def is_all_photos_view(self) -> bool:
        value = self.static_selection()
        return bool(value) and value.casefold() == ALL_PHOTOS_TITLE.casefold()

    def is_recently_deleted_view(self) -> bool:
        value = self.static_selection()
        return bool(value) and value.casefold() == "recently deleted"

    def sidebar_model(self):
        return self._sidebar.tree_model()
