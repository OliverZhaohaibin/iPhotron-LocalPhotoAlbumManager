"""Qt adapter exposing :class:`GalleryCollectionStore` as a list model."""

from __future__ import annotations

import logging
import os
from functools import partial
from pathlib import Path
from typing import Any, Callable, Dict, Optional

from PySide6.QtCore import (
    QAbstractListModel,
    QModelIndex,
    QSize,
    Qt,
    QThread,
    QTimer,
    Slot,
)
from PySide6.QtCore import (
    Signal as QtSignal,
)
from PySide6.QtGui import QImage, QPixmap

from iPhoto.application.dtos import AssetDTO
from iPhoto.application.services.video_preparation_service import VideoPreparationRequest
from iPhoto.application.ports import EditServicePort
from iPhoto.bootstrap.startup_profile import mark
from iPhoto.domain.models.query import AssetQuery
from iPhoto.gui.detail_pipeline import AssetSourceIdentity, DetailPrefetchDescriptor
from iPhoto.gui.gallery_demand import AssetViewportDemand
from iPhoto.gui.ui.models.roles import Roles, role_names
from iPhoto.infrastructure.services.performance_events import (
    emit_perf_event,
    perf_logging_enabled,
)
from iPhoto.infrastructure.services.thumbnail_cache_service import (
    ThumbnailCacheService,
    ThumbnailDemandSnapshot,
    ThumbnailPrefetchCandidate,
)
from iPhoto.utils.geocoding import resolve_location_name

from .gallery_collection_store import GalleryCollectionStore
from .gallery_demand_coordinator import GalleryDemandCoordinator
from .gallery_thumbnail_hint_loader import (
    GalleryThumbnailCandidate,
    GalleryThumbnailHintLoader,
    GalleryThumbnailHintRequest,
    GalleryThumbnailHintResult,
)
from .gallery_tile import GalleryTileRecord, GalleryTileSnapshot
from .gallery_window_loader import (
    AssetIdentity,
    GallerySelectionAnchorRetryTicket,
    GalleryWindowLoader,
    GalleryWindowResult,
)

_LOGGER = logging.getLogger(__name__)
_TRUE_ENV_VALUES = {"1", "true", "yes", "on"}
_STARTUP_GALLERY_WARMUP_TIMEOUT_MS = 2000
_MAX_PUBLISHED_THUMBNAIL_OVERRIDES = 2048


def _startup_hang_diag_enabled() -> bool:
    return os.environ.get("IPHOTO_STARTUP_HANG_DIAG", "").strip().lower() in _TRUE_ENV_VALUES


def _runtime_diag_enabled() -> bool:
    return os.environ.get("IPHOTO_RUNTIME_DIAG", "").strip().lower() in _TRUE_ENV_VALUES


class GalleryListModelAdapter(QAbstractListModel):
    """Expose a pure Python collection store to Qt item views."""

    _scan_batch_received = QtSignal(object)
    _thumbnail_event_received = QtSignal(int, object, object)
    thumbnailBackfillProgress = QtSignal(Path, int, int)
    thumbnailBackfillCompleted = QtSignal(Path)
    thumbnailBackfillFailed = QtSignal(Path, str)
    thumbnailBackfillReset = QtSignal()
    startupGalleryReady = QtSignal()
    startupFirstFrameReady = QtSignal()
    windowUpdateStarted = QtSignal()
    windowUpdateFinished = QtSignal()
    persistentRowsRequested = QtSignal(object)

    def __init__(
        self,
        store: GalleryCollectionStore,
        thumbnail_service: ThumbnailCacheService,
        edit_service_getter: Callable[[], EditServicePort | None] | None = None,
        parent=None,
    ) -> None:
        super().__init__(parent)
        self._store = store
        self._thumbnails = thumbnail_service
        self._edit_service_getter = edit_service_getter
        self._thumb_size = QSize(512, 512)
        self._surface_sizes: dict[str, QSize] = {"gallery": QSize(512, 512)}
        self._current_row = -1
        self._current_path: Path | None = None
        self._placeholder_start: int | None = None
        self._last_snapshot: Optional[tuple[int, object, int]] = None
        self._last_selection_signature: tuple[str, str, str] | None = None
        self._last_window_identity_signature: tuple[str, ...] | None = None
        self._duration_cache: dict[Path, float] = {}
        self._pending_prioritize_range: tuple[int, int] | None = None
        self._viewport_generation = 0
        self._viewport_demand: AssetViewportDemand | None = None
        self._demand_coordinator = GalleryDemandCoordinator()
        self._pending_thumbnail_rows: set[int] = set()
        self._locally_stale_thumbnail_paths: set[Path] = set()
        self._published_thumbnail_paths: dict[Path, None] = {}
        self._window_loader = GalleryWindowLoader(self)
        self._window_loader.resultReady.connect(self._on_window_result)
        self._window_loader.requestsDropped.connect(self._store.discard_window_requests)
        self._thumbnail_hint_loader = GalleryThumbnailHintLoader(self)
        self._thumbnail_hint_loader.resultReady.connect(self._on_thumbnail_hint_result)
        self._thumbnail_hint_request_id = 0
        self._pending_scan_batch_count = 0
        self._pending_thumbnail_backfill_completions: list[Path] = []
        self._pending_selection_anchor_retry: (
            GallerySelectionAnchorRetryTicket | None
        ) = None
        self._thumbnail_event_source: Any | None = None
        self._thumbnail_event_generation = 0
        self._thumbnail_event_connections: list[tuple[Any, Callable[..., None]]] = []
        self._startup_diag_logged_source = False
        self._startup_diag_logged_viewport = False
        self._startup_diag_logged_window = False
        self._startup_diag_logged_thumbnail_ready = False
        self._startup_gallery_visible_logged = False
        self._startup_usable_thumbnail_logged = False
        self._startup_gallery_warmup_active = False
        self._startup_gallery_ready_emitted = False
        self._startup_gallery_window_seen = False
        self._startup_gallery_viewport_seen = False
        self._startup_gallery_thumbnail_seen = False
        self._startup_gallery_heartbeat_count = 0
        self._runtime_diag_heartbeat_count = 0
        self._prioritize_timer = QTimer(self)
        self._prioritize_timer.setSingleShot(True)
        self._prioritize_timer.setInterval(16)
        self._prioritize_timer.timeout.connect(self._flush_pending_prioritize_rows)
        self._thumbnail_update_timer = QTimer(self)
        self._thumbnail_update_timer.setSingleShot(True)
        self._thumbnail_update_timer.setInterval(16)
        self._thumbnail_update_timer.timeout.connect(self._flush_thumbnail_updates)
        self._micro_trim_timer = QTimer(self)
        self._micro_trim_timer.setSingleShot(True)
        self._micro_trim_timer.setInterval(0)
        self._micro_trim_timer.timeout.connect(self._trim_micro_cache_step)
        self._scan_batch_timer = QTimer(self)
        self._scan_batch_timer.setSingleShot(True)
        self._scan_batch_timer.setInterval(150)
        self._scan_batch_timer.timeout.connect(self._flush_pending_scan_batches)
        self._selection_anchor_retry_timer = QTimer(self)
        self._selection_anchor_retry_timer.setSingleShot(True)
        self._selection_anchor_retry_timer.timeout.connect(
            self._retry_selection_anchor
        )
        self._startup_gallery_heartbeat_timer = QTimer(self)
        self._startup_gallery_heartbeat_timer.setSingleShot(False)
        self._startup_gallery_heartbeat_timer.setInterval(250)
        self._startup_gallery_heartbeat_timer.timeout.connect(
            self._log_startup_gallery_heartbeat
        )
        self._runtime_diag_heartbeat_timer = QTimer(self)
        self._runtime_diag_heartbeat_timer.setSingleShot(False)
        self._runtime_diag_heartbeat_timer.setInterval(1000)
        self._runtime_diag_heartbeat_timer.timeout.connect(
            self._log_runtime_diag_heartbeat
        )
        self._startup_gallery_timeout_timer = QTimer(self)
        self._startup_gallery_timeout_timer.setSingleShot(True)
        self._startup_gallery_timeout_timer.setInterval(
            _STARTUP_GALLERY_WARMUP_TIMEOUT_MS
        )
        self._startup_gallery_timeout_timer.timeout.connect(
            self._on_startup_gallery_warmup_timeout
        )
        # Compatibility for older tests/embedders that inspected the old name.
        self._startup_first_frame_heartbeat_timer = self._startup_gallery_heartbeat_timer
        self._scan_batch_received.connect(
            self._enqueue_scan_batch_on_ui_thread,
            Qt.ConnectionType.QueuedConnection,
        )
        self._thumbnail_event_received.connect(
            self._apply_thumbnail_event,
            Qt.ConnectionType.QueuedConnection,
        )
        self._store.set_window_request_handler(self._window_loader.request)
        self._store.set_window_publisher(self._publish_window, self._persistent_rows)

        self._store.window_changed.connect(self._on_window_changed)
        window_published = getattr(self._store, "window_published", None)
        if window_published is not None:
            window_published.connect(self._on_versioned_window_published)
        self._store.data_changed.connect(self._on_source_changed)
        self._store.row_changed.connect(self._on_row_changed)
        anchor_retry_signal = getattr(
            self._store,
            "selection_anchor_retry_requested",
            None,
        )
        anchor_retry_connect = getattr(anchor_retry_signal, "connect", None)
        if callable(anchor_retry_connect):
            anchor_retry_connect(self._schedule_selection_anchor_retry)
        self._thumbnails.thumbnailReady.connect(self._on_thumbnail_ready)
        thumbnail_status_signal = getattr(self._thumbnails, "thumbnailStatusChanged", None)
        thumbnail_status_connect = getattr(thumbnail_status_signal, "connect", None)
        if callable(thumbnail_status_connect):
            thumbnail_status_connect(self._on_thumbnail_status_changed)
        self._bind_thumbnail_events(self._current_asset_query_service())
        if _runtime_diag_enabled():
            self._runtime_diag_heartbeat_timer.start()

    @classmethod
    def create(
        cls,
        *,
        asset_query_service,
        thumbnail_service: ThumbnailCacheService,
        edit_service_getter: Callable[[], EditServicePort | None] | None = None,
        library_root: Optional[Path] = None,
        parent=None,
    ) -> "GalleryListModelAdapter":
        store = GalleryCollectionStore(asset_query_service, library_root)
        return cls(
            store,
            thumbnail_service,
            edit_service_getter=edit_service_getter,
            parent=parent,
        )

    @property
    def store(self) -> GalleryCollectionStore:
        return self._store

    @property
    def _thumbnail_hint_candidates_by_row(self) -> dict[int, GalleryThumbnailCandidate]:
        """Compatibility view; ownership lives in GalleryDemandCoordinator."""

        return self._demand_coordinator.hint_candidates_by_row

    @_thumbnail_hint_candidates_by_row.setter
    def _thumbnail_hint_candidates_by_row(
        self,
        value: dict[int, GalleryThumbnailCandidate],
    ) -> None:
        self._demand_coordinator.hint_candidates_by_row = value

    def roleNames(self) -> Dict[int, bytes]:  # type: ignore[override]
        return role_names(super().roleNames())

    def rowCount(self, parent=QModelIndex()) -> int:  # type: ignore[override]
        return 0 if parent.isValid() else self._store.count()

    def columnCount(self, parent=QModelIndex()) -> int:  # type: ignore[override]
        return 0 if parent.isValid() else 1

    def flags(self, index: QModelIndex) -> Qt.ItemFlags:  # type: ignore[override]
        if self._placeholder_start is not None and index.row() >= self._placeholder_start:
            return Qt.ItemFlag.NoItemFlags
        return super().flags(index)

    def _persistent_rows(self) -> set[int]:
        rows = {index.row() for index in self.persistentIndexList()}
        self.persistentRowsRequested.emit(rows)
        return rows

    def detail_prefetch_descriptor(
        self,
        row: int,
    ) -> DetailPrefetchDescriptor | None:
        """Return an in-memory full-source prefetch descriptor without I/O."""

        asset = self._store.asset_at(int(row))
        if asset is None:
            return None
        return DetailPrefetchDescriptor(
            row=int(row),
            asset_id=str(asset.id),
            path=asset.abs_path,
            is_video=bool(asset.is_video),
            source_identity=AssetSourceIdentity.from_info(
                asset.abs_path,
                {
                    **dict(asset.metadata or {}),
                    "bytes": asset.size_bytes,
                    "w": asset.width,
                    "h": asset.height,
                },
            ),
        )

    def data(self, index: QModelIndex, role: int = Qt.ItemDataRole.DisplayRole) -> Any:  # type: ignore[override]
        if not index.isValid():
            return None

        row = index.row()
        role_int = int(role)

        if role_int == Roles.IS_CURRENT:
            return row == self._current_row
        if role_int == Roles.IS_SPACER:
            return False

        asset: Optional[AssetDTO] = self._store.asset_at(row)
        if not asset:
            if role_int in (Roles.ABS, Roles.ASSET_ID):
                identity = self._store.identity_at(row)
                if identity:
                    path, asset_id = identity
                    return str(path) if role_int == Roles.ABS else asset_id
            if role_int == Roles.TILE_SNAPSHOT:
                return GalleryTileSnapshot(
                    record=None,
                    micro_image=None,
                    full_pixmap=None,
                    loading_state="placeholder",
                    is_current=row == self._current_row,
                )
            return None

        if role_int == Qt.ItemDataRole.DisplayRole:
            return asset.rel_path.name
        if role_int == Roles.TILE_SNAPSHOT:
            return self._tile_snapshot_for_asset(row, asset, "gallery")
        if role_int == Qt.DecorationRole:
            if (
                asset.abs_path in self._locally_stale_thumbnail_paths
                or (
                    asset.thumbnail_state != "ready"
                    and asset.abs_path not in self._published_thumbnail_paths
                )
            ):
                return None
            return self.full_thumbnail(row, "gallery")
        if role_int == Qt.ItemDataRole.ToolTipRole:
            return str(asset.abs_path)

        if role_int == Roles.REL:
            return str(asset.rel_path)
        if role_int == Roles.ABS:
            return str(asset.abs_path)
        if role_int == Roles.ASSET_ID:
            return asset.id
        if role_int == Roles.IS_IMAGE:
            return asset.is_image
        if role_int == Roles.IS_VIDEO:
            return asset.is_video
        if role_int == Roles.IS_LIVE:
            return asset.is_live
        if role_int == Roles.LIVE_GROUP_ID:
            metadata = asset.metadata or {}
            return metadata.get("live_photo_group_id")
        if role_int in (Roles.LIVE_MOTION_REL, Roles.LIVE_MOTION_ABS):
            motion_rel, motion_abs = self._resolve_live_motion(asset)
            if role_int == Roles.LIVE_MOTION_ABS:
                return str(motion_abs) if motion_abs else None
            return str(motion_rel) if motion_rel else None
        if role_int == Roles.SIZE:
            return {
                "duration": self._effective_video_duration(asset),
                "width": asset.width,
                "height": asset.height,
                "bytes": asset.size_bytes,
            }
        if role_int == Roles.DT:
            return asset.created_at
        if role_int == Roles.FEATURED:
            return asset.is_favorite
        if role_int == Roles.LOCATION:
            metadata = asset.metadata or {}
            location = metadata.get("location") or metadata.get("place")
            if isinstance(location, str) and location.strip():
                return location
            gps = metadata.get("gps")
            if isinstance(gps, dict):
                resolved = resolve_location_name(gps)
                if resolved:
                    metadata["location"] = resolved
                    return resolved
            components = [metadata.get("city"), metadata.get("state"), metadata.get("country")]
            normalized = [str(item).strip() for item in components if item]
            return ", ".join(normalized) if normalized else None
        if role_int == Roles.MICRO_THUMBNAIL:
            if (
                asset.thumbnail_state != "ready"
                or asset.abs_path in self._locally_stale_thumbnail_paths
            ):
                return None
            return asset.micro_thumbnail
        if role_int == Roles.INFO:
            return self.info_for_row(row)
        if role_int == Roles.IS_PANO:
            return asset.is_pano
        return None

    def preview_descriptor(self, row: int) -> VideoPreparationRequest | None:
        """Snapshot a playable row without sidecar, filesystem or partner-query I/O."""
        asset = self._store.asset_at(int(row))
        if asset is None or not (asset.is_video or asset.is_live):
            return None
        metadata = asset.metadata or {}
        media_path = asset.abs_path if asset.is_video else None
        partner_rel = metadata.get("live_partner_rel")
        if asset.is_live and isinstance(partner_rel, str) and partner_rel:
            partner = Path(partner_rel)
            root = self._store.library_root()
            media_path = partner if partner.is_absolute() else root / partner if root else None
        return VideoPreparationRequest(
            str(asset.id), asset.abs_path, media_path, asset.is_live,
            {**{key: metadata[key] for key in (
                "source_mtime_ns", "index_revision", "video_rotation_cw",
                "video_linux_180_hint", "color_transfer",
            ) if key in metadata},
             "w": asset.width, "h": asset.height, "dur": asset.duration, "bytes": asset.size_bytes},
        )

    def tile_snapshot(self, row: int, surface_id: str = "gallery") -> GalleryTileSnapshot:
        """Return one surface-sized tile snapshot without performing I/O."""

        asset = self._store.asset_at(int(row))
        if asset is None:
            return GalleryTileSnapshot(
                record=None,
                micro_image=None,
                full_pixmap=None,
                loading_state="placeholder",
                is_current=int(row) == self._current_row,
            )
        return self._tile_snapshot_for_asset(int(row), asset, str(surface_id))

    def full_thumbnail(self, row: int, surface_id: str = "gallery") -> Any:
        """Peek one surface's full thumbnail from L1 only."""

        asset = self._store.asset_at(int(row))
        if asset is None or asset.abs_path in self._locally_stale_thumbnail_paths:
            return None
        if (
            asset.thumbnail_state != "ready"
            and asset.abs_path not in self._published_thumbnail_paths
        ):
            return None
        size = self._surface_sizes.get(str(surface_id), self._surface_sizes["gallery"])
        return self._thumbnails.peek_full_thumbnail(asset.abs_path, size)

    def _tile_snapshot_for_asset(
        self,
        row: int,
        asset: AssetDTO,
        surface_id: str,
    ) -> GalleryTileSnapshot:
        thumbnail_current = (
            asset.abs_path not in self._locally_stale_thumbnail_paths
            and (
                asset.thumbnail_state == "ready"
                or asset.abs_path in self._published_thumbnail_paths
            )
        )
        full = self.full_thumbnail(row, surface_id) if thumbnail_current else None
        micro = (
            asset.micro_thumbnail
            if thumbnail_current
            and asset.thumbnail_state == "ready"
            and isinstance(asset.micro_thumbnail, QImage)
            else None
        )
        loading_state = (
            "full"
            if isinstance(full, QPixmap) and not full.isNull()
            else "micro"
            if micro is not None and not micro.isNull()
            else "placeholder"
        )
        return GalleryTileSnapshot(
            record=GalleryTileRecord(
                asset_id=str(asset.id),
                abs_path=asset.abs_path,
                rel_path=asset.rel_path,
                media_type=asset.media_type,
                duration=asset.duration,
                is_favorite=asset.is_favorite,
                is_live=asset.is_live,
                is_pano=asset.is_pano,
            ),
            micro_image=micro,
            full_pixmap=full if isinstance(full, QPixmap) else None,
            loading_state=loading_state,
            is_current=row == self._current_row,
        )

    def info_for_row(self, row: int) -> Optional[dict[str, Any]]:
        asset = self._store.asset_at(row)
        if asset is None:
            return None
        info = asset.metadata.copy() if asset.metadata else {}
        info.update(
            {
                "rel": str(asset.rel_path),
                "abs": str(asset.abs_path),
                "name": asset.rel_path.name,
                "is_video": asset.is_video,
                "w": asset.width,
                "h": asset.height,
                "dur": asset.duration,
                "bytes": asset.size_bytes,
            }
        )
        return info

    def asset_dto(self, row: int) -> Optional[AssetDTO]:
        return self._store.asset_at(row)

    @Slot(int, result="QVariant")
    def get(self, row: int):
        idx = self.index(row, 0)
        return self.data(idx, Roles.ABS)

    def row_for_path(self, path: Path) -> int | None:
        return self._store.row_for_path(path)

    def cached_row_for_path(self, path: Path) -> int | None:
        """Return a cached row without performing database or filesystem I/O."""

        return self._store.cached_row_for_path(path)

    def begin_startup_gallery_warmup(self) -> None:
        """Prioritize startup Gallery demand without starving guard thumbnails."""

        self._startup_gallery_warmup_active = True
        self._startup_gallery_ready_emitted = False
        self._startup_gallery_window_seen = False
        self._startup_gallery_viewport_seen = False
        self._startup_gallery_thumbnail_seen = False
        self._startup_gallery_heartbeat_count = 0
        self._startup_gallery_visible_logged = False
        self._startup_usable_thumbnail_logged = False
        if _startup_hang_diag_enabled():
            self._startup_gallery_heartbeat_timer.start()
        else:
            self._startup_gallery_heartbeat_timer.stop()
        self._startup_gallery_timeout_timer.start()
        mark("gallery_startup_warmup.begin")
        _LOGGER.info("Gallery startup: warmup begin")

    def begin_startup_first_frame_gate(self, *, timeout_ms: int = 3000) -> None:
        """Compatibility wrapper for older startup wiring."""

        del timeout_ms
        self.begin_startup_gallery_warmup()

    def prioritize_rows(self, first: int, last: int) -> None:
        first = max(0, int(first))
        last = max(first, int(last))
        self._pending_prioritize_range = (first, last)
        if not self._prioritize_timer.isActive():
            self._prioritize_timer.start()

    @Slot(object)
    def update_viewport(self, state: object) -> None:
        """Continuously reconcile micro warm-up and full-thumbnail demand."""

        if not isinstance(state, AssetViewportDemand):
            return
        if not self._startup_diag_logged_viewport:
            self._startup_diag_logged_viewport = True
            _LOGGER.info(
                "Gallery startup: first viewport demand rows=%s-%s generation=%s bucket=%s intent=%s",
                state.visible_first,
                state.visible_last,
                state.generation,
                state.display_bucket,
                state.intent,
            )
        self._demand_coordinator.update_viewport(
            state,
            root=self._store.active_root() or self._store.library_root(),
            query=self._store.current_query(),
            collection_revision=self._current_collection_revision(),
        )
        effective = self._demand_coordinator.viewport_for(state.surface_id) or state
        surface_size = QSize(effective.display_bucket, effective.display_bucket)
        self._surface_sizes[effective.surface_id] = surface_size
        if effective.surface_id == "gallery":
            self._thumb_size = surface_size
        if effective.surface_id == "gallery":
            self._viewport_generation = effective.generation
            self._viewport_demand = effective
        gallery_startup = self._startup_gallery_warmup_active and effective.surface_id == "gallery"
        if gallery_startup:
            self._startup_gallery_viewport_seen = True
            mark("gallery_startup_warmup.viewport_demand")
            self._store.reconcile_viewport_demand(effective)
            self._request_thumbnail_hints(effective, guard_only=True)
        else:
            self._store.reconcile_viewport_demand(effective)
            self._request_thumbnail_hints(effective)
        self._reconcile_full_thumbnail_demand(effective.surface_id)

    def release_viewport_surface(self, surface_id: str) -> None:
        """Release one view's row, hint, and thumbnail leases."""

        surface_id = str(surface_id)
        self._window_loader.discard_queued(surface_id)
        self._thumbnail_hint_loader.discard_queued(surface_id)
        self._demand_coordinator.release_viewport(surface_id)
        release_store = getattr(self._store, "release_viewport_demand", None)
        if callable(release_store):
            release_store(surface_id)
        release_thumbnails = getattr(self._thumbnails, "release_surface_demand", None)
        if callable(release_thumbnails):
            release_thumbnails(surface_id)
        if surface_id == "gallery":
            self._viewport_demand = None

    @Slot()
    def _flush_pending_prioritize_rows(self) -> None:
        pending = self._pending_prioritize_range
        self._pending_prioritize_range = None
        if pending is None:
            return
        self._store.prioritize_rows(*pending)

    @Slot(object)
    def _on_window_result(self, result: GalleryWindowResult) -> None:
        anchor_result = result.selection_anchor_result
        emit_perf_event(
            "gallery_window_result_received",
            generation=result.generation,
            requested_revision=result.requested_revision,
            collection_revision=result.collection_revision,
            rows=len(result.rows),
            total_count=result.total_count,
            refresh_after_commit=result.refresh_after_commit,
            error=result.error,
            anchor_status=(anchor_result.status if anchor_result is not None else None),
        )
        applied = self._store.apply_window_result(result)
        emit_perf_event(
            "gallery_window_result_applied",
            generation=result.generation,
            collection_revision=result.collection_revision,
            applied=applied,
            model_rows=self.rowCount(),
        )
        if applied:
            if self._startup_gallery_warmup_active:
                self._startup_gallery_window_seen = True
                mark("gallery_startup_warmup.first_window_applied")
                if not self._startup_gallery_visible_logged:
                    self._startup_gallery_visible_logged = True
                    mark("startup.first_gallery_visible")
            if not self._startup_diag_logged_window:
                self._startup_diag_logged_window = True
                _LOGGER.info(
                    "Gallery startup: first window result generation=%s rows=%s total=%s error=%s",
                    result.generation,
                    len(result.rows),
                    result.total_count,
                    result.error,
                )
            if self._store.row_cache_needs_trim() and not self._micro_trim_timer.isActive():
                self._micro_trim_timer.start()
            self._reconcile_full_thumbnail_demand(None if result.refresh_after_commit else result.surface_id)
            self._maybe_finish_startup_gallery_warmup("window_applied")

    @Slot()
    def _trim_micro_cache_step(self) -> None:
        if self._store.trim_row_cache_step() and not self._micro_trim_timer.isActive():
            self._micro_trim_timer.start()

    @Slot(object)
    def handle_scan_batch(self, batch: object) -> None:
        """Queue ready scan/backfill batches onto the adapter's Qt thread."""

        if QThread.currentThread() is self.thread():
            self._enqueue_scan_batch_on_ui_thread(batch)
        else:
            self._scan_batch_received.emit(batch)

    @Slot(object)
    def _enqueue_scan_batch_on_ui_thread(self, batch: object) -> bool:
        rows = getattr(batch, "rows", None)
        emit_perf_event(
            "gallery_scan_batch_received",
            collection_revision=getattr(batch, "collection_revision", None),
            ready_count=getattr(batch, "ready_count", None),
            row_count=len(rows) if isinstance(rows, (list, tuple)) else None,
            pending_batches=self._pending_scan_batch_count,
        )
        record_batch = getattr(self._store, "record_scan_batch", None)
        if callable(record_batch):
            if record_batch(batch):
                self._pending_scan_batch_count += 1
                if not self._scan_batch_timer.isActive():
                    self._scan_batch_timer.start()
                return True
            return False

        handle_batch = getattr(self._store, "handle_scan_batch", None)
        if callable(handle_batch):
            handle_batch(batch)
        return False

    @Slot(object)
    def _enqueue_thumbnail_backfill_completion_on_ui_thread(
        self,
        batch: object,
    ) -> None:
        """Apply a terminal backfill batch before publishing UI completion."""

        refresh_pending = self._enqueue_scan_batch_on_ui_thread(batch)
        root = getattr(batch, "root", None)
        if root is None:
            return
        path = Path(root)
        if refresh_pending:
            self._pending_thumbnail_backfill_completions.append(path)
        else:
            self.thumbnailBackfillCompleted.emit(path)

    @Slot()
    def _flush_pending_scan_batches(self) -> None:
        if self._pending_scan_batch_count <= 0:
            return
        coalesced_count = self._pending_scan_batch_count
        self._pending_scan_batch_count = 0
        emit_perf_event(
            "gallery_scan_batches_flushed",
            coalesced_count=coalesced_count,
        )
        flush = getattr(self._store, "flush_pending_scan_refresh", None)
        if callable(flush):
            flush()
        else:
            self._on_source_changed()
        completed_roots = tuple(self._pending_thumbnail_backfill_completions)
        self._pending_thumbnail_backfill_completions.clear()
        for root in completed_roots:
            self.thumbnailBackfillCompleted.emit(root)

    def _schedule_thumbnail_backfill_refresh(self) -> None:
        """Compatibility no-op for old tests/fakes that emit this signal."""

    def _flush_pending_thumbnail_backfill(self) -> None:
        """Compatibility no-op after backfill completion became event-driven."""

    def pin_row(self, row: int) -> None:
        self._store.pin_row(row)

    def rebind_asset_query_service(
        self,
        asset_query_service,
        library_root: Optional[Path],
    ) -> None:
        self._last_snapshot = None
        self._last_selection_signature = None
        self._last_window_identity_signature = None
        self._duration_cache.clear()
        self._locally_stale_thumbnail_paths.clear()
        self._published_thumbnail_paths.clear()
        self._demand_coordinator.reset()
        self._thumbnail_hint_request_id += 1
        self._thumbnail_hint_loader.cancel_pending()
        self._bind_thumbnail_events(asset_query_service)
        self._store.rebind_asset_query_service(asset_query_service, library_root)

    @Slot(object)
    def _schedule_selection_anchor_retry(self, ticket: object) -> None:
        self._selection_anchor_retry_timer.stop()
        if not isinstance(ticket, GallerySelectionAnchorRetryTicket):
            self._pending_selection_anchor_retry = None
            return
        self._pending_selection_anchor_retry = ticket
        self._selection_anchor_retry_timer.start(max(0, int(ticket.delay_ms)))

    @Slot()
    def _retry_selection_anchor(self) -> None:
        ticket = self._pending_selection_anchor_retry
        self._pending_selection_anchor_retry = None
        if ticket is not None:
            self._store.retry_selection_anchor(ticket)

    def invalidate_thumbnail(
        self,
        path_str: str,
        *,
        desired_revision: str | None = None,
        retained_thumbnail: bool = False,
    ) -> None:
        path = Path(path_str)
        if not retained_thumbnail:
            if desired_revision:
                self._locally_stale_thumbnail_paths.add(path)
                self._published_thumbnail_paths.pop(path, None)
            sizes = {size.width(): size for size in self._surface_sizes.values()}
            for size in sizes.values():
                self._thumbnails.invalidate(path, size=size, desired_revision=desired_revision)
        self._duration_cache.pop(path, None)
        row = self._store.row_for_path(path)
        if row is None:
            return
        # Decoration lookups are intentionally memory-only, so invalidation
        # alone would leave the filmstrip showing its micro thumbnail until a
        # later viewport-demand refresh.  Queue the edited asset immediately.
        if retained_thumbnail:
            self._locally_stale_thumbnail_paths.discard(path)
        elif desired_revision:
            self._thumbnails.get_thumbnail(
                path,
                self._thumb_size,
                priority="high",
                thumbnail_state="stale",
                thumb_revision=desired_revision,
            )
        else:
            self._thumbnails.get_thumbnail(
                path,
                self._thumb_size,
                priority="high",
            )
        if not retained_thumbnail:
            self._reconcile_full_thumbnail_demand()
        idx = self.index(row, 0)
        if idx.isValid():
            self.dataChanged.emit(
                idx,
                idx,
                [Qt.DecorationRole, Roles.TILE_SNAPSHOT, Roles.SIZE],
            )

    def update_favorite(self, row: int, is_favorite: bool) -> None:
        self._store.update_favorite_status(row, is_favorite)
        idx = self.index(row, 0)
        if idx.isValid():
            self.dataChanged.emit(idx, idx, [Roles.FEATURED, Roles.TILE_SNAPSHOT])

    def optimistic_move_paths(
        self,
        paths: list[Path],
        destination_root: Path,
        *,
        is_delete: bool,
    ) -> bool:
        removed_rows, inserted_dtos = self._store.apply_optimistic_move(
            paths,
            destination_root,
            is_delete=is_delete,
        )
        if removed_rows:
            rows = sorted(set(removed_rows), reverse=True)
            for row in rows:
                self.beginRemoveRows(QModelIndex(), row, row)
                self._store.remove_rows([row], emit=False)
                self.endRemoveRows()
        if inserted_dtos:
            start = self.rowCount()
            end = start + len(inserted_dtos) - 1
            self.beginInsertRows(QModelIndex(), start, end)
            self._store.append_dtos(inserted_dtos)
            self.endInsertRows()
        return bool(removed_rows or inserted_dtos)

    def clear_pending_moves_for_paths(self, paths: list[Path]) -> bool:
        changed = self._store.clear_pending_moves_for_paths(paths)
        if changed:
            self._store.reload_current_selection()
        return changed

    def rollback_pending_moves(self) -> bool:
        changed = self._store.clear_all_pending_moves()
        if changed:
            self._store.reload_current_selection()
        return changed

    def removeRows(self, row: int, count: int, parent: QModelIndex = QModelIndex()) -> bool:  # type: ignore[override]
        if count <= 0 or row < 0:
            return False
        rows = list(range(row, row + count))
        self.beginRemoveRows(parent, row, row + count - 1)
        self._store.remove_rows(rows, emit=False)
        self.endRemoveRows()
        return True

    def set_current_row(self, row: int) -> None:
        """Set the positional current row for legacy callers."""

        self._set_current_asset(row, path=self._current_path)

    def set_current_asset(
        self,
        authoritative_row: int | None,
        path: Path,
    ) -> int | None:
        """Project semantic selection onto a cached Filmstrip visual row."""

        return self._set_current_asset(authoritative_row, path=Path(path))

    def _set_current_asset(
        self,
        authoritative_row: int | None,
        *,
        path: Path | None,
    ) -> int | None:
        visual_row = (
            int(authoritative_row)
            if authoritative_row is not None and int(authoritative_row) >= 0
            else None
        )
        if visual_row is None and path is not None:
            visual_row = self._store.cached_row_for_path(path)
        row = visual_row if visual_row is not None and visual_row >= 0 else -1
        path_changed = path != self._current_path
        self._current_path = path
        if self._current_row == row and not path_changed:
            return visual_row
        old_row = self._current_row
        self._current_row = row
        if old_row >= 0:
            idx = self.index(old_row, 0)
            if idx.isValid():
                self.dataChanged.emit(
                    idx,
                    idx,
                    [Roles.IS_CURRENT, Roles.TILE_SNAPSHOT, Qt.ItemDataRole.SizeHintRole],
                )
        if row >= 0:
            idx = self.index(row, 0)
            if idx.isValid():
                self.dataChanged.emit(
                    idx,
                    idx,
                    [Roles.IS_CURRENT, Roles.TILE_SNAPSHOT, Qt.ItemDataRole.SizeHintRole],
                )
        return visual_row

    def metadata_for_path(self, path: Path) -> Optional[Dict[str, Any]]:
        dto = self._store.find_dto_by_path(path)
        if not dto:
            return None
        meta = dto.metadata.copy() if dto.metadata else {}
        meta.update(
            {
                "is_live": dto.is_live,
                "rel": str(dto.rel_path),
                "abs": str(dto.abs_path),
            }
        )
        if dto.is_live:
            motion_rel, motion_abs = self._resolve_live_motion(dto)
            if motion_abs:
                meta["live_motion_abs"] = str(motion_abs)
            if motion_rel:
                meta["live_motion_rel"] = str(motion_rel)
        return meta

    def _resolve_live_motion(self, asset: AssetDTO) -> tuple[Optional[Path], Optional[Path]]:
        metadata = asset.metadata or {}
        live_partner_rel = metadata.get("live_partner_rel")
        live_role = metadata.get("live_role")
        if isinstance(live_partner_rel, str) and live_partner_rel and live_role != 1:
            rel_path = Path(live_partner_rel)
            if rel_path.is_absolute():
                return rel_path, rel_path
            library_root = self._store.library_root()
            if library_root is not None:
                return rel_path, library_root / rel_path
            return rel_path, None

        group_id = metadata.get("live_photo_group_id")
        if not group_id:
            return None, None
        partner = self._store.live_partner_for(asset.id, self._store.library_root())
        if partner is not None and partner.is_video:
            return partner.rel_path, partner.abs_path
        return None, None

    def _publish_window(
        self,
        count: int,
        destinations: dict[AssetIdentity, int],
        set_count: Callable[[int], None],
        publish_rows: Callable[[], None],
    ) -> None:
        """Resize the virtual row slots and update their sorted mappings in one turn."""

        previous_count = self.rowCount()
        reordered = any(
            (previous := self._store.identity_at(row)) is not None and previous != identity
            for identity, row in destinations.items() if row < previous_count
        ) or any(
            (identity := self._store.identity_at(row)) is not None and destinations.get(identity) != row
            for row in self._persistent_rows()
        )
        if count == previous_count and not reordered:
            publish_rows()
            return

        emit_perf_event(
            "gallery_window_model_update",
            before=previous_count, after=count, reordered=reordered,
        )
        self.windowUpdateStarted.emit()
        if count > previous_count:
            # Append inert slots while Qt still observes the old sorted rows.
            self.beginInsertRows(QModelIndex(), previous_count, count - 1)
            set_count(count)
            if reordered:
                self._placeholder_start = previous_count
            else:
                publish_rows()
                self._reanchor_current_asset_from_cache()
            self.endInsertRows()

        if reordered:
            self.layoutAboutToBeChanged.emit()
            indexes = self.persistentIndexList()
            destination_rows = [destinations.get(self._store.identity_at(index.row())) for index in indexes]
            publish_rows()
            self._placeholder_start = count if count < previous_count else None
            self._reanchor_current_asset_from_cache()
            new_indexes = [
                self.index(row, index.column()) if row is not None else QModelIndex()
                for index, row in zip(indexes, destination_rows, strict=True)
            ]
            self.changePersistentIndexList(indexes, new_indexes)
            self.layoutChanged.emit()

        if count < previous_count:
            self.beginRemoveRows(QModelIndex(), count, previous_count - 1)
            set_count(count)
            if not reordered:
                publish_rows()
                self._reanchor_current_asset_from_cache()
            self._placeholder_start = None
            self.endRemoveRows()
        self.windowUpdateFinished.emit()

    def _on_versioned_window_published(self, order_changed: bool) -> None:
        self._reanchor_current_asset_from_cache()
        self._last_snapshot = self._store.snapshot_signature()
        self._last_selection_signature = self._selection_signature()
        self._last_window_identity_signature = self._window_identity_signature(self._last_snapshot[1])
        if order_changed:
            self._duration_cache.clear()
            self._demand_coordinator.hint_candidates_by_row.clear()
            self._republish_thumbnail_demand_for_collection_revision()

    def _on_source_changed(self) -> None:
        # The store cache already contains the new revision when this callback
        # runs.  Re-anchor the visual current item by its stable path before
        # views receive modelAboutToBeReset; carrying the old numeric row into
        # the reset would briefly expand/highlight a different asset.
        self._reanchor_current_asset_from_cache()
        count = self._store.count()
        current_snapshot = self._store.snapshot_signature()
        current_selection_signature = self._selection_signature()
        current_window_identity = self._window_identity_signature(current_snapshot[1])
        if (
            self._last_snapshot == current_snapshot
            and self._last_selection_signature == current_selection_signature
            and self._last_window_identity_signature == current_window_identity
        ):
            return
        self._duration_cache.clear()
        old_snapshot = self._last_snapshot
        old_selection_signature = self._last_selection_signature
        old_window_identity = self._last_window_identity_signature
        self._last_snapshot = current_snapshot
        self._last_selection_signature = current_selection_signature
        self._last_window_identity_signature = current_window_identity
        collection_revision_changed = (
            old_snapshot is not None and old_snapshot[2] != current_snapshot[2]
        )
        if collection_revision_changed:
            self._demand_coordinator.hint_candidates_by_row.clear()
        if (
            old_snapshot is not None
            and old_selection_signature == current_selection_signature
            and old_window_identity == current_window_identity
            and old_snapshot[0] == count
        ):
            self._emit_data_refresh(old_snapshot[1], current_snapshot[1])
            if self._current_row >= count:
                self._current_row = -1
            if collection_revision_changed:
                self._republish_thumbnail_demand_for_collection_revision()
            return
        emit_perf_event(
            "gallery_model_reset",
            rows=count,
            window=current_snapshot[1],
            collection_revision=current_snapshot[2],
        )
        if not self._startup_diag_logged_source:
            self._startup_diag_logged_source = True
            _LOGGER.info(
                "Gallery startup: first source reset rows=%s window=%s revision=%s",
                count,
                current_snapshot[1],
                current_snapshot[2],
            )
        self.beginResetModel()
        self.endResetModel()
        if self._current_row >= count:
            self._current_row = -1
        if collection_revision_changed:
            self._republish_thumbnail_demand_for_collection_revision()

    def _reanchor_current_asset_from_cache(self) -> None:
        path = self._current_path
        if path is None:
            return
        cached_row = (
            None if self._store.selection_anchor_status(path) == "missing"
            else self._store.cached_row_for_path(path)
        )
        self._current_row = -1 if cached_row is None else cached_row

    def _republish_thumbnail_demand_for_collection_revision(self) -> None:
        """Rebuild guard demand even when the viewport itself did not move."""

        for surface_id, demand in tuple(self._demand_coordinator.viewports.items()):
            self._ensure_coordinator_viewport(demand)
            effective = self._demand_coordinator.viewport_for(surface_id) or demand
            if surface_id == "gallery":
                self._viewport_demand = effective
                self._viewport_generation = effective.generation
            self._request_thumbnail_hints(
                effective,
                guard_only=self._startup_gallery_warmup_active and surface_id == "gallery",
            )
        self._reconcile_full_thumbnail_demand()

    def _emit_data_refresh(
        self,
        previous_window: object,
        current_window: object,
    ) -> None:
        count = self.rowCount()
        if count <= 0:
            return
        windows = self._normalise_window_ranges(previous_window) + self._normalise_window_ranges(
            current_window
        )
        if not windows:
            windows = ((0, count - 1),)
        merged: list[list[int]] = []
        for first, last in sorted(windows):
            first = max(0, min(first, count - 1))
            last = max(first, min(last, count - 1))
            if merged and first <= merged[-1][1] + 1:
                merged[-1][1] = max(merged[-1][1], last)
            else:
                merged.append([first, last])
        for first, last in merged:
            emit_perf_event(
                "gallery_model_data_refresh",
                rows=count,
                first=first,
                last=last,
            )
            top = self.index(first, 0)
            bottom = self.index(last, 0)
            if top.isValid() and bottom.isValid():
                self.dataChanged.emit(top, bottom, [])

    def _window_identity_signature(
        self,
        window: object,
    ) -> tuple[str, ...] | None:
        count = self.rowCount()
        if count <= 0:
            return ()
        windows = self._normalise_window_ranges(window)
        if not windows:
            return None
        identity: list[str] = []
        for range_first, range_last in windows:
            first = max(0, min(range_first, count - 1))
            last = max(first, min(range_last, count - 1))
            for row in range(first, last + 1):
                asset = self._store.asset_at(row)
                if asset is None:
                    return None
                key = (
                    getattr(asset, "id", None)
                    or getattr(asset, "abs_path", None)
                    or getattr(asset, "rel_path", None)
                )
                if key is None:
                    return None
                identity.append(str(key))
        return tuple(identity)

    @staticmethod
    def _normalise_window_ranges(window: object) -> tuple[tuple[int, int], ...]:
        if window is None:
            return ()
        if (
            isinstance(window, tuple)
            and len(window) == 2
            and all(isinstance(value, int) for value in window)
        ):
            return ((int(window[0]), int(window[1])),)
        if isinstance(window, (tuple, list)):
            ranges: list[tuple[int, int]] = []
            for candidate in window:
                if (
                    isinstance(candidate, (tuple, list))
                    and len(candidate) == 2
                    and all(isinstance(value, int) for value in candidate)
                ):
                    ranges.append((int(candidate[0]), int(candidate[1])))
            return tuple(ranges)
        return ()

    def _selection_signature(self) -> tuple[str, str, str]:
        active_root = getattr(self._store, "active_root", lambda: None)()
        current_query = getattr(self._store, "current_query", lambda: None)()
        current_direct = getattr(self._store, "current_direct_assets", lambda: None)()
        direct_key = ""
        if current_direct is not None:
            direct_key = repr(
                [
                    str(getattr(asset, "abs_path", None) or getattr(asset, "path", ""))
                    for asset in current_direct
                ]
            )
        return (str(active_root), repr(current_query), direct_key)

    def _on_window_changed(self, first: int, last: int) -> None:
        count = self.rowCount()
        if count <= 0:
            return
        if self._duration_cache:
            for _row, dto in self._store.cached_rows(first, last):
                self._duration_cache.pop(dto.abs_path, None)
        demands = tuple(self._demand_coordinator.viewports.values())
        ranges = []
        if demands:
            for demand in demands:
                visible_first = max(first, demand.visible_first)
                visible_last = min(last, demand.visible_last)
                if visible_last >= visible_first:
                    ranges.append((visible_first, visible_last))
        elif self._viewport_demand is not None:
            visible_first = max(first, self._viewport_demand.visible_first)
            visible_last = min(last, self._viewport_demand.visible_last)
            if visible_last >= visible_first:
                ranges.append((visible_first, visible_last))
        else:
            ranges.append((first, last))
        for range_first, range_last in dict.fromkeys(ranges):
            range_first = max(0, min(range_first, count - 1))
            range_last = max(range_first, min(range_last, count - 1))
            top = self.index(range_first, 0)
            bottom = self.index(range_last, 0)
            if top.isValid() and bottom.isValid():
                self.dataChanged.emit(top, bottom, [])

    def _on_thumbnail_ready(self, path: Path) -> None:
        path = Path(path)
        was_locally_stale = path in self._locally_stale_thumbnail_paths
        self._locally_stale_thumbnail_paths.discard(path)
        row = self._store.cached_row_for_path(path)
        if row is None:
            return
        asset = self._store.asset_at(row)
        if was_locally_stale or (
            asset is not None and asset.thumbnail_state != "ready"
        ):
            self._published_thumbnail_paths[path] = None
            if (
                len(self._published_thumbnail_paths)
                > _MAX_PUBLISHED_THUMBNAIL_OVERRIDES
            ):
                self._published_thumbnail_paths.pop(
                    next(iter(self._published_thumbnail_paths))
                )
        else:
            self._published_thumbnail_paths.pop(path, None)
        if not self._startup_diag_logged_thumbnail_ready:
            self._startup_diag_logged_thumbnail_ready = True
            mark("gallery_startup_warmup.first_full_thumbnail_ready")
            _LOGGER.info("Gallery startup: first thumbnail ready row=%s path=%s", row, path)
        if self._startup_gallery_warmup_active:
            self._startup_gallery_thumbnail_seen = True
        self._pending_thumbnail_rows.add(row)
        if not self._thumbnail_update_timer.isActive():
            self._thumbnail_update_timer.start()

    def _on_thumbnail_status_changed(self, path: Path) -> None:
        del path
        self._maybe_finish_startup_gallery_warmup("thumbnail_status")

    @Slot()
    def _flush_thumbnail_updates(self) -> None:
        rows = sorted(self._pending_thumbnail_rows)
        self._pending_thumbnail_rows.clear()
        if not rows:
            return
        demand = self._viewport_demand
        track_startup_milestone = (
            self._startup_gallery_warmup_active
            and self._startup_gallery_window_seen
            and self._startup_gallery_viewport_seen
            and demand is not None
        )
        usable_startup_thumbnail_updated = False

        def _emit_range(first: int, last: int) -> None:
            nonlocal usable_startup_thumbnail_updated
            emitted = self._emit_thumbnail_range(first, last)
            if (
                emitted
                and track_startup_milestone
                and demand is not None
                and first <= demand.visible_last
                and last >= demand.visible_first
            ):
                usable_startup_thumbnail_updated = True

        range_first = rows[0]
        range_last = rows[0]
        for row in rows[1:]:
            if row == range_last + 1:
                range_last = row
                continue
            _emit_range(range_first, range_last)
            range_first = range_last = row
        _emit_range(range_first, range_last)
        if usable_startup_thumbnail_updated and not self._startup_usable_thumbnail_logged:
            self._startup_usable_thumbnail_logged = True
            mark("startup.first_usable_thumbnail")
        self._maybe_finish_startup_gallery_warmup("thumbnail_ready")

    def _emit_thumbnail_range(self, first: int, last: int) -> bool:
        top = self.index(first, 0)
        bottom = self.index(last, 0)
        if top.isValid() and bottom.isValid():
            self.dataChanged.emit(
                top,
                bottom,
                [Qt.DecorationRole, Roles.TILE_SNAPSHOT],
            )
            return True
        return False

    def _finish_startup_gallery_warmup(self, reason: str) -> None:
        if not self._startup_gallery_warmup_active and self._startup_gallery_ready_emitted:
            return
        self._startup_gallery_warmup_active = False
        self._startup_gallery_ready_emitted = True
        self._startup_gallery_heartbeat_timer.stop()
        self._startup_gallery_timeout_timer.stop()
        mark("gallery_startup_warmup.ready", reason=reason)
        _LOGGER.info(
            "Gallery startup: warmup ready reason=%s window=%s viewport=%s thumbnail=%s",
            reason,
            self._startup_gallery_window_seen,
            self._startup_gallery_viewport_seen,
            self._startup_gallery_thumbnail_seen,
        )
        self.startupGalleryReady.emit()
        self.startupFirstFrameReady.emit()
        if self._viewport_demand is not None:
            QTimer.singleShot(0, self._restore_full_thumbnail_demand_after_startup)

    @Slot()
    def _restore_full_thumbnail_demand_after_startup(self) -> None:
        try:
            self._reconcile_full_thumbnail_demand()
        except Exception:  # noqa: BLE001 - optional startup recovery path
            _LOGGER.exception("Gallery startup: full thumbnail demand restore failed")

    def _finish_startup_first_frame_gate(self, reason: str) -> None:
        """Compatibility wrapper for older tests."""

        self._finish_startup_gallery_warmup(reason)

    def _maybe_finish_startup_gallery_warmup(self, reason: str) -> None:
        if not self._startup_gallery_warmup_active or self._startup_gallery_ready_emitted:
            return
        if not self._startup_gallery_window_seen or not self._startup_gallery_viewport_seen:
            return
        demand = self._viewport_demand
        if demand is None:
            return
        visible_rows = self._store.cached_rows(*demand.visible_range)
        visible_paths = tuple(dict.fromkeys(Path(dto.abs_path) for _row, dto in visible_rows))
        if not visible_paths:
            if self.rowCount() == 0:
                self._finish_startup_gallery_warmup("empty_gallery")
            return
        status_getter = getattr(self._thumbnails, "demand_status", None)
        if not callable(status_getter):
            return
        status = status_getter(visible_paths, self._thumb_size)
        if getattr(status, "is_terminal", False):
            self._finish_startup_gallery_warmup(reason)

    def _startup_gallery_status_snapshot(self) -> tuple[int, str]:
        demand = self._viewport_demand
        if demand is None:
            return 0, "no_viewport"
        try:
            visible_rows = self._store.cached_rows(*demand.visible_range)
        except Exception as exc:  # noqa: BLE001 - diagnostic fallback
            return 0, f"visible_rows_error={type(exc).__name__}"
        visible_paths = tuple(dict.fromkeys(Path(dto.abs_path) for _row, dto in visible_rows))
        if not visible_paths:
            return 0, "no_visible_paths"
        status_getter = getattr(self._thumbnails, "demand_status", None)
        if not callable(status_getter):
            return len(visible_paths), "unavailable"
        try:
            status = status_getter(visible_paths, self._thumb_size)
        except Exception as exc:  # noqa: BLE001 - diagnostic fallback
            return len(visible_paths), f"status_error={type(exc).__name__}"
        status_parts = []
        for name in ("resident", "queued", "active", "staged", "failed", "missing"):
            status_parts.append(f"{name}={getattr(status, name, 'n/a')}")
        status_parts.append(f"terminal={getattr(status, 'is_terminal', 'n/a')}")
        return len(visible_paths), " ".join(status_parts)

    @Slot()
    def _on_startup_gallery_warmup_timeout(self) -> None:
        if not self._startup_gallery_warmup_active or self._startup_gallery_ready_emitted:
            return
        visible_count, status = self._startup_gallery_status_snapshot()
        _LOGGER.warning(
            "Gallery startup: warmup timeout window=%s viewport=%s thumbnail=%s "
            "visible_paths=%s status=%s",
            self._startup_gallery_window_seen,
            self._startup_gallery_viewport_seen,
            self._startup_gallery_thumbnail_seen,
            visible_count,
            status,
        )
        self._finish_startup_gallery_warmup("timeout")

    def _log_startup_gallery_heartbeat(self) -> None:
        if not self._startup_gallery_warmup_active:
            self._startup_gallery_heartbeat_timer.stop()
            return
        self._startup_gallery_heartbeat_count += 1
        visible_depth = len(getattr(self._thumbnails, "_publish_visible", ()))
        guard_depth = len(getattr(self._thumbnails, "_publish_guard", ()))
        prefetch_depth = len(getattr(self._thumbnails, "_publish_prefetch", ()))
        queued_visible = len(getattr(self._thumbnails, "_queued_tasks", {}))
        prefetch_active = int(getattr(self._thumbnails, "_prefetch_active_tasks", 0))
        _LOGGER.info(
            "Gallery startup: warmup heartbeat count=%s source=%s window=%s viewport=%s "
            "thumbnail=%s visible_depth=%s guard_depth=%s prefetch_depth=%s "
            "queued_visible=%s prefetch_active=%s",
            self._startup_gallery_heartbeat_count,
            self._startup_diag_logged_source,
            self._startup_gallery_window_seen,
            self._startup_gallery_viewport_seen,
            self._startup_gallery_thumbnail_seen,
            visible_depth,
            guard_depth,
            prefetch_depth,
            queued_visible,
            prefetch_active,
        )
        if self._startup_gallery_heartbeat_count >= 12:
            self._startup_gallery_heartbeat_timer.stop()

    @Slot()
    def _log_runtime_diag_heartbeat(self) -> None:
        if not _runtime_diag_enabled():
            self._runtime_diag_heartbeat_timer.stop()
            return
        self._runtime_diag_heartbeat_count += 1
        snapshot_getter = getattr(self._store, "diagnostic_snapshot", None)
        snapshot = snapshot_getter() if callable(snapshot_getter) else {}
        if not isinstance(snapshot, dict):
            snapshot = {}
        emit_perf_event(
            "runtime_gui_heartbeat",
            heartbeat=self._runtime_diag_heartbeat_count,
            model_current_row=self._current_row,
            viewport_generation=self._viewport_generation,
            pending_scan_batches=self._pending_scan_batch_count,
            **snapshot,
        )

    def _reconcile_full_thumbnail_demand(self, surface_id: str | None = None) -> None:
        if not self._demand_coordinator.viewports and self._viewport_demand is not None:
            self._ensure_coordinator_viewport(self._viewport_demand)
        surface_ids = (
            (str(surface_id),)
            if surface_id is not None
            else tuple(self._demand_coordinator.viewports)
        )
        for current_surface in surface_ids:
            self._reconcile_surface_thumbnail_demand(current_surface)

    def _reconcile_surface_thumbnail_demand(self, surface_id: str) -> None:
        demand = self._demand_coordinator.viewport_for(surface_id)
        if demand is None:
            return
        self._ensure_coordinator_viewport(demand)
        demand = self._demand_coordinator.viewport_for(surface_id) or demand
        visible_rows = self._store.cached_rows(*demand.visible_range)
        if self._startup_gallery_warmup_active and surface_id == "gallery":
            startup_snapshot = self._startup_thumbnail_snapshot(demand, visible_rows)
            if startup_snapshot is not None:
                mark("gallery_startup_warmup.visible_demand_reconciled")
                self._submit_thumbnail_demand(surface_id, startup_snapshot)
                self._maybe_finish_startup_gallery_warmup("demand_terminal")
            return
        prefetched_rows = dict(self._store.cached_rows(*demand.full_prefetch_range))
        visible_count = demand.visible_last - demand.visible_first + 1
        guard_rows = tuple(demand.iter_full_guard_rows())
        speculative_rows = tuple(demand.iter_full_speculative_rows())
        snapshot = self._demand_coordinator.build_thumbnail_snapshot(
            surface_id=surface_id,
            visible_rows=visible_rows,
            prefetched_rows=prefetched_rows,
            size=self._surface_sizes.get(surface_id, self._surface_sizes["gallery"]),
        )
        if snapshot is None:
            return
        if perf_logging_enabled():
            full_count = 0
            micro_count = 0
            for _row, dto in visible_rows:
                if self._thumbnails.has_full_thumbnail(
                    dto.abs_path,
                    self._surface_sizes.get(surface_id, self._surface_sizes["gallery"]),
                ) is True:
                    full_count += 1
                elif isinstance(dto.micro_thumbnail, QImage) and not dto.micro_thumbnail.isNull():
                    micro_count += 1
            guard_resident = sum(
                1
                for row in guard_rows
                if row in prefetched_rows
                and self._thumbnails.has_full_thumbnail(
                    prefetched_rows[row].abs_path,
                    self._surface_sizes.get(surface_id, self._surface_sizes["gallery"]),
                )
            )
            emit_perf_event(
                "gallery_visible_layers",
                surface_id=surface_id,
                generation=demand.generation,
                phase=demand.phase,
                visible=visible_count,
                full=full_count,
                micro=micro_count,
                placeholder=max(0, visible_count - full_count - micro_count),
            )
            emit_perf_event(
                "gallery_full_resident_before_visible",
                surface_id=surface_id,
                generation=demand.generation,
                guard_rows=len(guard_rows),
                speculative_rows=len(speculative_rows),
                resident=guard_resident,
                guard_coverage=(guard_resident / len(guard_rows) if guard_rows else 1.0),
            )
        self._submit_thumbnail_demand(surface_id, snapshot)

    def _submit_thumbnail_demand(
        self,
        surface_id: str,
        snapshot: ThumbnailDemandSnapshot,
    ) -> None:
        # Keep the established Gallery entry point for embedders; secondary
        # surfaces use the explicit lease API.
        if surface_id == "gallery":
            self._thumbnails.reconcile_demand(snapshot)
            return
        upsert = getattr(self._thumbnails, "upsert_surface_demand", None)
        if callable(upsert):
            upsert(surface_id, snapshot)

    def _startup_thumbnail_snapshot(
        self,
        demand: AssetViewportDemand,
        visible_rows: list[tuple[int, AssetDTO]],
    ):
        guard_rows = dict(self._store.cached_rows(*demand.full_guard_range))
        snapshot = self._demand_coordinator.build_thumbnail_snapshot(
            surface_id="gallery",
            visible_rows=visible_rows,
            prefetched_rows=guard_rows,
            size=self._thumb_size,
        )
        if snapshot is None:
            return None
        return ThumbnailDemandSnapshot(
            revision=snapshot.revision,
            size=snapshot.size,
            visible_paths=snapshot.visible_paths,
            guard_paths=snapshot.guard_paths,
            speculative_paths=(),
            candidates=tuple(
                candidate for candidate in snapshot.candidates if candidate.kind == "guard"
            ),
            phase=demand.phase,
            intent=demand.intent,
        )

    def _request_thumbnail_hints(
        self,
        demand: AssetViewportDemand,
        *,
        guard_only: bool = False,
    ) -> None:
        if demand.intent == "continuous_burst":
            self._thumbnail_hint_request_id += 1
            self._thumbnail_hint_loader.discard_queued(demand.surface_id)
            return
        query = self._store.current_query()
        root = self._store.active_root() or self._store.library_root()
        query_service = self._current_asset_query_service()
        reader = getattr(query_service, "read_thumbnail_hint_window", None)
        ordered_rows = (
            tuple(demand.iter_full_guard_rows())
            if guard_only
            else tuple(demand.iter_full_prefetch_rows())
        )
        if (
            not isinstance(query, AssetQuery)
            or root is None
            or not callable(reader)
            or not ordered_rows
        ):
            return
        guard_rows = frozenset(demand.iter_full_guard_rows())
        if guard_only:
            first = max(0, min(ordered_rows))
            last = max(ordered_rows)
        else:
            first = demand.full_prefetch_first
            last = demand.full_prefetch_last
        emit_perf_event(
            "gallery_thumbnail_hint_requested",
            generation=demand.generation,
            intent=demand.intent,
            first=first,
            limit=last - first + 1,
            guard_rows=len(guard_rows),
            guard_only=guard_only,
        )
        self._thumbnail_hint_request_id += 1
        request_id = self._thumbnail_hint_request_id
        self._thumbnail_hint_loader.request(
            GalleryThumbnailHintRequest(
                request_id=request_id,
                generation=demand.generation,
                collection_revision=self._current_collection_revision(),
                root=Path(root),
                query=query,
                query_service=query_service,
                first=first,
                limit=last - first + 1,
                ordered_rows=ordered_rows,
                guard_rows=guard_rows,
                surface_id=demand.surface_id,
            )
        )

    def _cached_thumbnail_candidates(
        self,
        ordered_rows: tuple[int, ...],
        prefetched_rows: dict[int, AssetDTO],
        guard_rows: frozenset[int],
    ) -> tuple[ThumbnailPrefetchCandidate, ...]:
        candidates: list[ThumbnailPrefetchCandidate] = []
        for rank, row in enumerate(ordered_rows):
            dto = prefetched_rows.get(row)
            if dto is None:
                continue
            l2_key = dto.thumb_cache_key
            if not isinstance(l2_key, str) or not l2_key.strip():
                metadata_key = dto.metadata.get("thumb_cache_key") if dto.metadata else None
                l2_key = metadata_key if isinstance(metadata_key, str) else None
            if not isinstance(l2_key, str) or not l2_key.strip():
                continue
            candidates.append(
                ThumbnailPrefetchCandidate(
                    row=row,
                    path=dto.abs_path,
                    l2_cache_key=l2_key,
                    kind="guard" if row in guard_rows else "far_speculative",
                    rank=rank,
                    thumbnail_state=dto.thumbnail_state,
                    thumb_revision=dto.thumb_revision,
                )
            )
        return tuple(candidates)

    def _current_hint_candidates(
        self,
        ordered_rows: tuple[int, ...],
        guard_rows: frozenset[int],
    ) -> tuple[GalleryThumbnailCandidate, ...]:
        return self._demand_coordinator.hint_candidates(ordered_rows, guard_rows)

    def _prune_thumbnail_hint_candidates(self, demand: AssetViewportDemand) -> None:
        del demand
        self._demand_coordinator.prune_hints()

    @Slot(object)
    def _on_thumbnail_hint_result(self, result: GalleryThumbnailHintResult) -> None:
        surface_id = getattr(result, "surface_id", "gallery")
        demand = self._demand_coordinator.viewport_for(surface_id)
        if demand is None and surface_id == "gallery" and self._viewport_demand is not None:
            self._ensure_coordinator_viewport(self._viewport_demand)
            demand = self._demand_coordinator.viewport_for(surface_id)
        if demand is None or demand.intent == "continuous_burst":
            return
        self._ensure_coordinator_viewport(demand)
        demand = self._demand_coordinator.viewport_for(surface_id) or demand
        merged = self._demand_coordinator.merge_hint_result(result)
        if not merged:
            return
        emit_perf_event(
            "gallery_next_screen_hint_coverage",
            generation=result.generation,
            current_generation=demand.generation,
            request_id=result.request_id,
            current_request_id=self._thumbnail_hint_request_id,
            guard=sum(
                candidate.kind == "guard" for candidate in result.candidates
            ),
            total=merged,
        )
        self._reconcile_full_thumbnail_demand(surface_id)

    def _ensure_coordinator_viewport(self, demand: AssetViewportDemand) -> None:
        """Keep private/test entry points on the same coordinator-owned state."""

        self._demand_coordinator.update_viewport(
            demand,
            root=self._store.active_root() or self._store.library_root(),
            query=self._store.current_query(),
            collection_revision=self._current_collection_revision(),
        )
        effective = self._demand_coordinator.viewport_for(demand.surface_id) or demand
        if demand.surface_id == "gallery":
            self._viewport_demand = effective

    def _thumbnail_hint_result_matches_current_selection(
        self,
        result: GalleryThumbnailHintResult,
    ) -> bool:
        root = self._store.active_root() or self._store.library_root()
        query = self._store.current_query()
        if root is None:
            return False
        return Path(result.root) == Path(root) and result.query == query

    def _thumbnail_hint_result_matches_current_revision(
        self,
        result: GalleryThumbnailHintResult,
    ) -> bool:
        current_revision = self._current_collection_revision()
        result_revision = int(result.collection_revision)
        return (
            result_revision <= 0
            or current_revision <= 0
            or result_revision == current_revision
        )

    def _current_collection_revision(self) -> int:
        order_revision = self._store.collection_order_revision()
        if isinstance(order_revision, int):
            return order_revision
        try:
            revision = self._store.snapshot_signature()[2]
        except (IndexError, TypeError, AttributeError):
            return 0
        return revision if isinstance(revision, int) else 0

    def _on_row_changed(self, row: int) -> None:
        idx = self.index(row, 0)
        if idx.isValid():
            self.dataChanged.emit(
                idx,
                idx,
                [Roles.FEATURED, Roles.INFO, Roles.LOCATION, Roles.SIZE, Roles.TILE_SNAPSHOT],
            )

    def _current_asset_query_service(self) -> Any | None:
        return getattr(self._store, "asset_query_service", None)

    def _bind_thumbnail_events(self, asset_query_service: Any | None) -> None:
        if asset_query_service is self._thumbnail_event_source:
            return

        self._thumbnail_event_generation += 1
        for signal, callback in self._thumbnail_event_connections:
            disconnect = getattr(signal, "disconnect", None)
            try:
                if callable(disconnect):
                    disconnect(callback)
            except (RuntimeError, TypeError, ValueError):
                pass
        self._thumbnail_event_connections.clear()
        self._scan_batch_timer.stop()
        self._pending_scan_batch_count = 0
        self._pending_thumbnail_backfill_completions.clear()
        self.thumbnailBackfillReset.emit()

        self._thumbnail_event_source = asset_query_service
        for name, handler in (
            ("thumbnail_ready_committed", self._enqueue_scan_batch_on_ui_thread),
            ("thumbnail_backfill_completed", self._enqueue_thumbnail_backfill_completion_on_ui_thread),
            ("thumbnail_backfill_progress", self._handle_thumbnail_backfill_progress),
            ("thumbnail_backfill_failed", self._handle_thumbnail_backfill_failed),
        ):
            signal = getattr(asset_query_service, name, None)
            connect = getattr(signal, "connect", None)
            if callable(connect):
                callback = partial(self._relay_thumbnail_event, self._thumbnail_event_generation, handler)
                connect(callback)
                self._thumbnail_event_connections.append((signal, callback))

    def _relay_thumbnail_event(
        self, generation: int, handler: Callable[..., None], *args: object,
    ) -> None:
        if QThread.currentThread() is self.thread():
            self._apply_thumbnail_event(generation, handler, args)
        else:
            self._thumbnail_event_received.emit(generation, handler, args)

    @Slot(int, object, object)
    def _apply_thumbnail_event(
        self, generation: int, handler: Callable[..., None], args: tuple[object, ...],
    ) -> None:
        if generation == self._thumbnail_event_generation:
            handler(*args)

    def _handle_thumbnail_backfill_progress(
        self,
        root: Path,
        current: int,
        total: int,
    ) -> None:
        self.thumbnailBackfillProgress.emit(Path(root), int(current), int(total))

    def _handle_thumbnail_backfill_failed(self, root: Path, error: str) -> None:
        self._store.finish_thumbnail_backfill(Path(root))
        self.thumbnailBackfillFailed.emit(Path(root), str(error))

    def _snapshot_hash(self, count: int) -> bytes:
        del count
        return repr(self._store.snapshot_signature()).encode("utf-8")

    @staticmethod
    def _get_asset_path_bytes(asset: object) -> bytes:
        abs_path = getattr(asset, "abs_path", None) or getattr(asset, "path", None)
        return b"" if abs_path is None else str(abs_path).encode("utf-8")

    def _effective_video_duration(self, asset: AssetDTO) -> float:
        if not asset.is_video:
            return asset.duration
        if asset.abs_path in self._duration_cache:
            return self._duration_cache[asset.abs_path]
        edit_service = self._edit_service_getter() if self._edit_service_getter else None
        if edit_service is not None:
            state = edit_service.describe_adjustments(
                asset.abs_path,
                duration_hint=asset.duration,
            )
            effective = (
                state.effective_duration_sec
                if state.effective_duration_sec is not None
                else asset.duration
            )
        else:
            effective = asset.duration
        self._duration_cache[asset.abs_path] = effective
        return effective
