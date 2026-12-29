"""Pure Python collection store backing gallery and filmstrip selection."""

from __future__ import annotations

import copy
import os
import time
from bisect import bisect_left
from collections import OrderedDict
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Optional, Protocol

from iPhoto.application.dtos import AssetDTO
from iPhoto.domain.models.query import AssetQuery, WindowResult
from iPhoto.gui.detail_profile import emit_detail_event
from iPhoto.gui.gallery_demand import (
    MICRO_QUERY_CHUNK,
    MICRO_WARM_LIMIT,
    AssetViewportDemand,
)
from iPhoto.gui.viewmodels.asset_dto_converter import (
    geotagged_asset_to_dto as _geotagged_asset_to_dto_fn,
)
from iPhoto.gui.viewmodels.asset_dto_converter import (
    is_legacy_thumb_path as _is_legacy_thumb_path_fn,
)
from iPhoto.gui.viewmodels.asset_dto_converter import (
    resolve_abs_path as _resolve_abs_path_fn,
)
from iPhoto.gui.viewmodels.asset_dto_converter import (
    scan_row_is_thumbnail as _scan_row_is_thumbnail_fn,
)
from iPhoto.gui.viewmodels.asset_dto_converter import (
    scan_row_to_dto as _scan_row_to_dto_fn,
)
from iPhoto.gui.viewmodels.asset_paging import (
    should_validate_paths as _should_validate_paths_fn,
)
from iPhoto.gui.viewmodels.gallery_window_loader import (
    AssetIdentity,
    GallerySelectionAnchor,
    GallerySelectionAnchorResult,
    GallerySelectionAnchorRetryTicket,
    GalleryWindowRequest,
    GalleryWindowResult,
    raw_offset_for_view_offset,
)
from iPhoto.gui.viewmodels.path_cache import PathExistsCache
from iPhoto.gui.viewmodels.pending_move_buffer import (
    _PendingMove,
)
from iPhoto.gui.viewmodels.pending_move_buffer import (
    pending_source_matches_query as _pending_source_matches_query_fn,
)
from iPhoto.gui.viewmodels.pending_move_buffer import (
    should_include_pending as _should_include_pending_fn,
)
from iPhoto.gui.viewmodels.signal import Signal
from iPhoto.infrastructure.services.performance_events import emit_perf_event


class GalleryAssetQuerySurface(Protocol):
    """Session-owned query surface used by the gallery collection store."""

    library_root: Path

    def count_query_assets(self, query: AssetQuery) -> int:
        """Return the number of assets matching *query*."""

    def read_query_asset_rows(
        self,
        root: Path,
        query: AssetQuery,
    ) -> Iterable[dict]:
        """Yield rows matching *query*, scoped to *root*."""

    def read_query_asset_window(
        self,
        root: Path,
        query: AssetQuery,
        first: int,
        limit: int,
    ) -> WindowResult:
        """Return a bounded scoped window for *query*."""

    def read_thumbnail_hint_window(
        self,
        root: Path,
        query: AssetQuery,
        first: int,
        limit: int,
    ) -> WindowResult:
        """Return paths and existing full-thumbnail cache keys."""

    def find_row_by_path(self, query: AssetQuery, path: Path) -> Optional[int]:
        """Return a row index for *path* inside *query*."""

    def find_live_partner(self, asset_id: str, source_path: Path) -> Optional[dict]:
        """Return a live partner row for *asset_id*."""


WindowPublisher = Callable[
    [int, dict[AssetIdentity, int], Callable[[int], None], Callable[[], None]], None
]


def _path_is_relative_to(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
    except ValueError:
        return False
    return True


def _contiguous_ranges(rows: Iterable[int]) -> tuple[tuple[int, int], ...]:
    ranges: list[tuple[int, int]] = []
    for row in sorted(rows):
        if ranges and row == ranges[-1][1] + 1:
            ranges[-1] = (ranges[-1][0], row)
        else:
            ranges.append((row, row))
    return tuple(ranges)


def _ranges_intersect(first_a: int, last_a: int, first_b: int, last_b: int) -> bool:
    return first_a <= last_b and first_b <= last_a


class GalleryCollectionStore:
    """Pure Python gallery data store with viewport-aware caching."""

    INITIAL_VISIBLE_ROWS = 80
    MIN_WINDOW_SIZE = 300
    MAX_WINDOW_SIZE = MICRO_WARM_LIMIT
    WINDOW_MULTIPLIER = 4
    LOOKBEHIND_SCREENS = 1
    LOOKAHEAD_SCREENS = 2
    HYSTERESIS_RATIO = 0.25
    ANCHOR_RETRY_DELAYS_MS = (100, 250, 500)

    def __init__(
        self,
        asset_query_service: GalleryAssetQuerySurface | None,
        library_root: Optional[Path] = None,
    ) -> None:
        self.data_changed = Signal()
        self.window_changed = Signal()
        self.window_published = Signal()
        self.count_changed = Signal()
        self.row_changed = Signal()
        self.row_loaded = Signal()
        self.thumbnail_backfill_scheduled = Signal()
        self.selection_anchor_changed = Signal()
        self.selection_anchor_retry_requested = Signal()

        self._asset_query_service = asset_query_service
        self._library_root = library_root or getattr(asset_query_service, "library_root", None)
        self._current_query: Optional[AssetQuery] = None
        self._selection_query: Optional[AssetQuery] = None
        self._selection_direct_assets: Optional[list] = None
        self._selection_library_root: Optional[Path] = library_root
        self._total_count = 0
        self._row_cache: OrderedDict[int, AssetDTO] = OrderedDict()
        self._retained_identities: dict[int, AssetIdentity] = {}
        self._persistent_rows: Callable[[], set[int]] = set
        self._window_range: Optional[tuple[int, int]] = None
        self._visible_range: Optional[tuple[int, int]] = None
        self._warm_range: Optional[tuple[int, int]] = None
        self._surface_demands: dict[str, AssetViewportDemand] = {}
        self._active_root: Optional[Path] = None
        self._path_cache = PathExistsCache()
        self._pending_moves: List[_PendingMove] = []
        self._pending_paths: set[str] = set()
        self._pinned_row: Optional[int] = None
        self._selection_anchor: GallerySelectionAnchor | None = None
        self._selection_anchor_status: str | None = None
        self._selection_version = 0
        self._selection_anchor_retry_ticket: (
            GallerySelectionAnchorRetryTicket | None
        ) = None
        self._selection_anchor_retry_inflight: (
            GallerySelectionAnchorRetryTicket | None
        ) = None
        self._selection_anchor_latest_result_generation = 0
        self._pending_scan_refresh = False
        self._pending_scan_rels: set[str] = set()
        self._thumbnail_backfill_windows: set[tuple[int, int]] = set()
        self._thumbnail_backfill_pending = False
        self._direct_mode = False
        self._collection_revision = 0
        self._snapshot_revision: int | None = None
        self._order_revision: int | None = None
        self._window_selection_generation = 0
        self._request_generation = 0
        self._demand_generation = 0
        self._pending_window_generations: set[int] = set()
        self._latest_commit_refresh: tuple[int, tuple[tuple[int, int], ...]] | None = None
        self._window_request_handler: Callable[[GalleryWindowRequest], None] | None = None
        self._window_publisher: WindowPublisher | None = None
        self._pending_row_loads: set[int] = set()

    def set_library_root(self, root: Optional[Path]) -> None:
        if self._library_root == root:
            return
        self._library_root = root
        self._reset_window_state(clear_pending=True)
        self.data_changed.emit()

    def set_asset_query_service(
        self,
        asset_query_service: GalleryAssetQuerySurface | None,
    ) -> None:
        if self._asset_query_service is asset_query_service:
            return
        self._asset_query_service = asset_query_service
        self._reset_window_state()
        self.data_changed.emit()

    def set_window_request_handler(
        self,
        handler: Callable[[GalleryWindowRequest], None] | None,
    ) -> None:
        """Use *handler* for non-blocking Gallery window requests."""

        self._window_request_handler = handler

    def rebind_asset_query_service(
        self,
        asset_query_service: GalleryAssetQuerySurface | None,
        library_root: Optional[Path],
    ) -> None:
        service_changed = self._asset_query_service is not asset_query_service
        library_changed = not self._library_roots_match(
            self._library_root,
            library_root,
        )
        if not service_changed and not library_changed:
            return

        self._asset_query_service = asset_query_service
        self._library_root = library_root
        self._reset_window_state(
            clear_pending=library_changed,
            preserve_selection_anchor=not library_changed,
        )
        self.data_changed.emit()

    @property
    def asset_query_service(self) -> GalleryAssetQuerySurface | None:
        return self._asset_query_service

    def set_active_root(self, root: Optional[Path]) -> None:
        self._active_root = root

    def set_window_publisher(
        self, publisher: WindowPublisher, persistent_rows: Callable[[], set[int]],
    ) -> None:
        """Let the model bracket mutations to its rows and count with Qt signals."""

        self._window_publisher = publisher
        self._persistent_rows = persistent_rows

    def active_root(self) -> Optional[Path]:
        return self._active_root

    def library_root(self) -> Optional[Path]:
        return self._library_root

    def current_query(self) -> Optional[AssetQuery]:
        return self._clone_query(self._selection_query) if self._selection_query is not None else None

    def current_direct_assets(self) -> Optional[list]:
        return list(self._selection_direct_assets) if self._selection_direct_assets is not None else None

    def load_selection(
        self,
        active_root: Optional[Path],
        *,
        query: Optional[AssetQuery] = None,
        direct_assets: Optional[list] = None,
        library_root: Optional[Path] = None,
        preserve_selection_anchor: bool = False,
    ) -> None:
        has_query = query is not None
        has_direct_assets = direct_assets is not None
        if has_query == has_direct_assets:
            raise ValueError("Exactly one of query or direct_assets must be provided.")

        preserve_selection_anchor = bool(
            preserve_selection_anchor
            and active_root == self._active_root
            and (library_root is None or library_root == self._library_root)
        )
        self.set_active_root(active_root)
        if query is not None:
            self._load_query(query, preserve_selection_anchor=preserve_selection_anchor)
            return

        resolved_library_root = library_root or self._library_root or active_root
        if resolved_library_root is None:
            raise ValueError("library_root is required when loading direct assets.")
        self._load_direct_assets(
            list(direct_assets or []),
            resolved_library_root,
            preserve_selection_anchor=preserve_selection_anchor,
        )

    def reload_current_selection(self) -> None:
        if self._selection_direct_assets is not None:
            self._load_direct_assets(
                list(self._selection_direct_assets),
                self._selection_library_root or self._library_root,
                preserve_selection_anchor=True,
            )
            return
        if self._selection_query is not None:
            self._load_query(
                self._selection_query,
                preserve_selection_anchor=True,
            )

    def _load_query(
        self,
        query: AssetQuery,
        *,
        preserve_selection_anchor: bool = False,
    ) -> None:
        old_total = self._total_count
        self._selection_query = self._clone_query(query)
        self._selection_direct_assets = None
        self._selection_library_root = self._library_root
        self._current_query = self._clone_query(query)
        self._direct_mode = False
        self._reset_window_state(
            preserve_selection_anchor=preserve_selection_anchor,
        )
        if self._window_request_handler is None:
            self._load_initial_window()
        else:
            self._visible_range = (0, max(0, self.INITIAL_VISIBLE_ROWS - 1))
            self._request_async_chunk(
                *self._visible_range,
                demand_generation=0,
                priority=0,
            )
        self._emit_refresh(old_total)

    def _load_direct_assets(
        self,
        assets: list,
        library_root: Path,
        *,
        preserve_selection_anchor: bool = False,
    ) -> None:
        old_total = self._total_count
        stored_assets = list(assets)
        self._selection_query = None
        self._selection_direct_assets = stored_assets
        self._selection_library_root = library_root
        self._current_query = None
        self._library_root = library_root
        self._direct_mode = True
        self._reset_window_state(
            preserve_selection_anchor=preserve_selection_anchor,
        )

        next_index = 0
        for asset in stored_assets:
            dto = self._geotagged_asset_to_dto(asset, library_root)
            if dto is not None and not self._dto_matches_pending_source(dto):
                self._row_cache[next_index] = dto
                next_index += 1

        self._total_count = len(self._row_cache)
        if self._total_count > 0:
            self._window_range = (0, self._total_count - 1)
            self._visible_range = self._window_range
        self._resolve_selection_anchor_from_cache(missing_if_absent=True)

        self._emit_refresh(old_total)

    def _emit_refresh(self, old_total: int) -> None:
        if old_total != self._total_count:
            self.count_changed.emit(old_total, self._total_count)
        self.data_changed.emit()
        if self._window_range is not None:
            self.window_changed.emit(*self._window_range)

    def asset_at(self, index: int) -> Optional[AssetDTO]:
        dto = self._row_cache.get(index)
        if dto is not None:
            self._row_cache.move_to_end(index)
        if dto is not None or self._direct_mode:
            return dto
        if index < 0 or index >= self._total_count:
            return None
        return None

    def identity_at(self, row: int) -> AssetIdentity | None:
        dto = self._row_cache.get(row)
        return (dto.abs_path, dto.id) if dto is not None else self._retained_identities.get(row)

    def _tracked_rows(self) -> set[int]:
        return self._persistent_rows().union(first for first, _ in self._visible_ranges_for_count(None))

    def _tracked_assets(self) -> frozenset[AssetIdentity]:
        return frozenset(
            identity for row in self._tracked_rows() if (identity := self.identity_at(row)) is not None
        )

    def ensure_row_loaded(self, row: int, *, emit_signals: bool = True) -> bool:
        """Load the bounded gallery window containing *row* if needed."""

        if row < 0:
            return False
        if row in self._row_cache:
            return True
        if self._direct_mode:
            return self.asset_at(row) is not None
        if self._current_query is None:
            return False
        if self._window_request_handler is not None:
            self._pending_row_loads.add(row)
            self._request_async_window(row, row)
            return False
        if self._total_count == 0 and self._window_range is None:
            self._load_initial_window()
        if row >= self._total_count:
            return False

        self._reload_window_for_visible_range(row, row, emit_signals=emit_signals)
        return row in self._row_cache

    def snapshot_signature(
        self,
    ) -> tuple[int, Optional[tuple[tuple[int, int], ...]], int]:
        ranges = self._cache_window_ranges()
        return (self._total_count, ranges or None, self._collection_revision)

    def collection_order_revision(self) -> int:
        return self._order_revision if self._order_revision is not None else self._collection_revision

    def diagnostic_snapshot(self) -> dict[str, object]:
        """Return privacy-safe in-memory state for opt-in runtime diagnostics."""

        anchor = self._selection_anchor
        return {
            "row_count": self._total_count,
            "cached_rows": len(self._row_cache),
            "window": self._window_range,
            "window_ranges": self._cache_window_ranges(),
            "visible": self._visible_range,
            "collection_revision": self._collection_revision,
            "pinned_row": self._pinned_row,
            "anchor_status": self._selection_anchor_status,
            "anchor_previous_row": anchor.previous_row if anchor is not None else None,
            "anchor_retry_attempt": (
                self._selection_anchor_retry_ticket.attempt
                if self._selection_anchor_retry_ticket is not None
                else self._selection_anchor_retry_inflight.attempt
                if self._selection_anchor_retry_inflight is not None
                else None
            ),
            "pending_window_requests": len(self._pending_window_generations),
            "pending_row_loads": len(self._pending_row_loads),
            "pending_scan_refresh": self._pending_scan_refresh,
            "pending_scan_rows": len(self._pending_scan_rels),
            "pending_moves": len(self._pending_moves),
        }

    def live_partner_for(self, asset_id: str, source_path: Path) -> Optional[AssetDTO]:
        find_live_partner = getattr(self._asset_query_service, "find_live_partner", None)
        if not callable(find_live_partner):
            return None
        row = find_live_partner(asset_id, source_path)
        if not isinstance(row, dict):
            return None
        active_root = self._library_root
        if active_root is None:
            return None
        rel = row.get("rel")
        if not isinstance(rel, str) or not rel:
            return None
        return self._scan_row_to_dto(active_root, rel, row)

    def find_dto_by_path(self, path: Path) -> Optional[AssetDTO]:
        target = self._normalize_abs_key(path)
        for dto in self._row_cache.values():
            if self._normalize_abs_key(dto.abs_path) == target:
                return dto
        if self._selection_direct_assets is not None:
            for asset in self._selection_direct_assets:
                dto = self._geotagged_asset_to_dto(
                    asset,
                    self._selection_library_root or self._library_root or path.parent,
                )
                if (
                    dto is not None
                    and not self._dto_matches_pending_source(dto)
                    and self._normalize_abs_key(dto.abs_path) == target
                ):
                    return dto
        return None

    def row_for_path(self, path: Path) -> Optional[int]:
        target = self._normalize_abs_key(path)
        if target in self._pending_paths:
            return None
        for row, dto in self._row_cache.items():
            if self._normalize_abs_key(dto.abs_path) == target:
                return row

        if self._selection_direct_assets is not None:
            library_root = self._selection_library_root or self._library_root
            if library_root is None:
                return None
            next_index = 0
            for asset in self._selection_direct_assets:
                dto = self._geotagged_asset_to_dto(asset, library_root)
                if dto is None or self._dto_matches_pending_source(dto):
                    continue
                if self._normalize_abs_key(dto.abs_path) == target:
                    return next_index
                next_index += 1
            return None

        if self._current_query is None or self._total_count <= 0:
            return None

        find_row_by_path = getattr(self._asset_query_service, "find_row_by_path", None)
        if not callable(find_row_by_path):
            return None
        raw_row = find_row_by_path(self._current_query, path)
        if raw_row is None:
            return None
        return self._pending_adjusted_view_row_for_raw_row(
            self._current_query,
            int(raw_row),
        )

    def count(self) -> int:
        return self._total_count

    def update_favorite_status(self, row: int, is_favorite: bool) -> None:
        dto = self._row_cache.get(row)
        if dto is None and row >= 0:
            dto = self.asset_at(row)
        if dto is None:
            return
        dto.is_favorite = is_favorite
        self.row_changed.emit(row)

    def update_asset_metadata(self, row: int, metadata: Dict[str, object]) -> None:
        dto = self._row_cache.get(row)
        if dto is None and row >= 0:
            dto = self.asset_at(row)
        if dto is None:
            return
        dto.metadata = dict(metadata)
        width = metadata.get("w")
        height = metadata.get("h")
        duration = metadata.get("dur")
        size_bytes = metadata.get("bytes")
        if isinstance(width, int) and width > 0:
            dto.width = width
        if isinstance(height, int) and height > 0:
            dto.height = height
        if isinstance(duration, (int, float)) and float(duration) >= 0.0:
            dto.duration = float(duration)
        if isinstance(size_bytes, int) and size_bytes >= 0:
            dto.size_bytes = size_bytes
        self.row_changed.emit(row)

    def remove_rows(self, rows: List[int], *, emit: bool = True) -> None:
        if not rows:
            return
        removed = sorted({row for row in rows if 0 <= row < self._total_count})
        if not removed:
            return

        old_total = self._total_count
        removed_set = set(removed)
        new_cache: Dict[int, AssetDTO] = {}
        removed_before = 0
        removed_index = 0
        removed_count = len(removed)
        for row in sorted(self._row_cache):
            while removed_index < removed_count and removed[removed_index] < row:
                removed_before += 1
                removed_index += 1
            if row in removed_set:
                continue
            new_cache[row - removed_before] = self._row_cache[row]

        self._row_cache = OrderedDict(sorted(new_cache.items()))
        self._retained_identities = {
            row - bisect_left(removed, row): identity
            for row, identity in self._retained_identities.items()
            if row not in removed_set
        }
        self._total_count = max(0, old_total - len(removed))
        self._window_range = None
        self._visible_range = None if self._total_count == 0 else self._visible_range

        if self._pinned_row is not None:
            if self._pinned_row in removed_set:
                self._pinned_row = None
                if self._selection_anchor is not None:
                    self._publish_selection_anchor_status(
                        "missing",
                        generation=self._request_generation,
                        collection_revision=self._collection_revision,
                        row=None,
                        elapsed_ms=0.0,
                    )
            else:
                shift = sum(1 for row in removed if row < self._pinned_row)
                self._pinned_row -= shift
                if self._selection_anchor is not None:
                    self._selection_anchor = GallerySelectionAnchor(
                        path=self._selection_anchor.path,
                        asset_id=self._selection_anchor.asset_id,
                        previous_row=self._pinned_row,
                        selection_version=self._selection_anchor.selection_version,
                    )

        if emit:
            self.count_changed.emit(old_total, self._total_count)
            if self._total_count > 0:
                self.window_changed.emit(max(0, removed[0] - 1), self._total_count - 1)
            self.data_changed.emit()

    def apply_optimistic_move(
        self,
        paths: List[Path],
        destination_root: Path,
        *,
        is_delete: bool,
    ) -> tuple[list[int], list[AssetDTO]]:
        if not paths:
            return [], []
        destination_album_path = self._album_path_for_root(destination_root)
        removed_rows: list[int] = []
        inserted_dtos: list[AssetDTO] = []
        cached_map = {
            self._normalize_abs_key(dto.abs_path): (idx, dto)
            for idx, dto in self._iter_cached_rows()
        }
        for path in paths:
            key = self._normalize_abs_key(path)
            if key in self._pending_paths:
                continue
            found = cached_map.get(key)
            if found is None:
                continue
            row, dto = found
            removed_rows.append(row)
            destination_abs = destination_root / path.name
            source_library_rel = self._rel_path_for_abs(path)
            destination_rel = self._rel_path_for_abs(destination_abs)
            moved_dto = AssetDTO(
                id=dto.id,
                abs_path=destination_abs,
                rel_path=destination_rel,
                media_type=dto.media_type,
                created_at=dto.created_at,
                width=dto.width,
                height=dto.height,
                duration=dto.duration,
                size_bytes=dto.size_bytes,
                metadata=dto.metadata,
                is_favorite=dto.is_favorite,
                is_live=dto.is_live,
                is_pano=dto.is_pano,
                micro_thumbnail=dto.micro_thumbnail,
                thumb_cache_key=dto.thumb_cache_key,
            )
            pending = _PendingMove(
                dto=moved_dto,
                source_id=str(dto.id) if dto.id else None,
                source_abs=path,
                source_library_rel=source_library_rel,
                source_album_path=self._album_path_for_rel(source_library_rel),
                destination_root=destination_root,
                destination_album_path=destination_album_path,
                destination_abs=destination_abs,
                destination_rel=destination_rel,
                is_delete=is_delete,
            )
            self._pending_moves.append(pending)
            self._pending_paths.add(key)
            if self._current_query and self._should_include_pending(pending, self._current_query):
                inserted_dtos.append(moved_dto)
        return removed_rows, inserted_dtos

    def clear_pending_moves_for_paths(self, paths: Iterable[Path]) -> bool:
        """Clear pending mutations whose source or destination matches *paths*."""

        keys = {self._normalize_abs_key(Path(path)) for path in paths}
        if not keys:
            return False
        before = len(self._pending_moves)
        self._pending_moves = [
            pending
            for pending in self._pending_moves
            if self._normalize_abs_key(pending.source_abs) not in keys
            and self._normalize_abs_key(pending.destination_abs) not in keys
        ]
        self._pending_paths = {
            self._normalize_abs_key(pending.source_abs)
            for pending in self._pending_moves
        }
        return len(self._pending_moves) != before

    def clear_all_pending_moves(self) -> bool:
        """Drop every optimistic mutation overlay for this collection store."""

        had_pending = bool(self._pending_moves or self._pending_paths)
        self._pending_moves.clear()
        self._pending_paths.clear()
        return had_pending

    def append_dtos(self, dtos: List[AssetDTO]) -> None:
        if not dtos:
            return
        start = self._total_count
        for offset, dto in enumerate(dtos):
            self._row_cache[start + offset] = dto
        old_total = self._total_count
        self._total_count += len(dtos)
        self.count_changed.emit(old_total, self._total_count)
        self.data_changed.emit()

    def prioritize_rows(self, first: int, last: int) -> None:
        if self._direct_mode or self._current_query is None:
            return
        if self._total_count == 0 and self._window_range is None:
            if self._window_request_handler is not None:
                self._visible_range = (max(0, first), max(first, last))
                self._request_async_window(*self._visible_range)
                return
            self._load_initial_window()
            if self._total_count == 0:
                return

        first = max(0, first)
        last = max(first, last)
        if self._total_count > 0:
            last = min(last, self._total_count - 1)
        self._visible_range = (first, last)

        if self._window_request_handler is not None:
            if self._window_needs_reload(first, last):
                self._request_async_window(first, last)
            return

        should_refresh = self._pending_scan_refresh and (
            first == 0 or self._window_rel_intersects_pending_scan(first, last)
        )
        if should_refresh or self._window_needs_reload(first, last):
            self._reload_window_for_visible_range(
                first,
                last,
                emit_signals=True,
                emit_source_changed=should_refresh,
            )

    def reconcile_viewport_demand(self, demand: AssetViewportDemand) -> None:
        """Warm visible, hot, and micro ranges without replacing cached rows."""

        self._surface_demands[demand.surface_id] = demand
        primary = self._surface_demands.get("gallery", demand)
        self._visible_range = primary.visible_range
        self._warm_range = primary.warm_range
        self._window_range = self._cache_window_range()
        self._demand_generation = max(self._demand_generation, int(demand.generation))
        if self._direct_mode or self._current_query is None:
            return
        if self._window_request_handler is None:
            self.prioritize_rows(*demand.warm_range)
            return
        if self._latest_commit_refresh is not None:
            _, windows = self._latest_commit_refresh
            if not any(
                start <= demand.visible_first and demand.visible_last < start + limit
                for start, limit in windows
            ):
                self._request_commit_refresh()

        chunks: list[tuple[int, float, int, int, int]] = []
        view_center = (demand.visible_first + demand.visible_last) / 2.0
        critical_first, critical_last = demand.full_guard_range
        if not all(row in self._row_cache for row in range(critical_first, critical_last + 1)):
            chunks.append((0, 0.0, 0, critical_first, critical_last))

        warm_chunks: list[tuple[int, float, int, int, int]] = []
        aligned_first = (demand.warm_first // MICRO_QUERY_CHUNK) * MICRO_QUERY_CHUNK
        for block_first in range(aligned_first, demand.warm_last + 1, MICRO_QUERY_CHUNK):
            block_last = min(self._total_count - 1, block_first + MICRO_QUERY_CHUNK - 1)
            if block_last < block_first:
                continue
            if all(row in self._row_cache for row in range(block_first, block_last + 1)):
                continue
            priority = (
                1
                if _ranges_intersect(
                    block_first,
                    block_last,
                    demand.full_prefetch_first,
                    demand.full_prefetch_last,
                )
                else 2
            )
            chunk_center = (block_first + block_last) / 2.0
            center_distance = abs(chunk_center - view_center)
            if demand.direction > 0:
                direction_tie = 0 if chunk_center >= view_center else 1
            elif demand.direction < 0:
                direction_tie = 0 if chunk_center <= view_center else 1
            else:
                direction_tie = 0
            warm_chunks.append(
                (priority, center_distance, direction_tie, block_first, block_last)
            )

        warm_count = demand.warm_last - demand.warm_first + 1
        block_budget = min(
            MICRO_WARM_LIMIT // MICRO_QUERY_CHUNK,
            max(1, (warm_count + MICRO_QUERY_CHUNK - 1) // MICRO_QUERY_CHUNK),
        )
        chunks.extend(sorted(warm_chunks)[:block_budget])

        for priority, _distance, _direction_tie, chunk_first, chunk_last in sorted(chunks):
            if all(row in self._row_cache for row in range(chunk_first, chunk_last + 1)):
                continue
            self._request_async_chunk(
                chunk_first,
                chunk_last,
                demand_generation=demand.generation,
                priority=priority,
                surface_id=demand.surface_id,
            )
        self.trim_row_cache_step()
        emit_perf_event(
            "gallery_viewport_demand",
            generation=demand.generation,
            phase=demand.phase,
            screens_per_second=round(demand.screens_per_second, 3),
            visible_count=demand.visible_last - demand.visible_first + 1,
            full_prefetch_count=(
                demand.full_prefetch_last - demand.full_prefetch_first + 1
            ),
            warm_count=demand.warm_last - demand.warm_first + 1,
            cached_count=len(self._row_cache),
            queued_chunks=len(chunks),
            surface_id=demand.surface_id,
        )

    def release_viewport_demand(self, surface_id: str) -> None:
        """Release one surface while retaining other sparse-window leases."""

        self._surface_demands.pop(str(surface_id), None)
        primary = self._surface_demands.get("gallery")
        if primary is None and self._surface_demands:
            primary = next(reversed(self._surface_demands.values()))
        self._visible_range = primary.visible_range if primary is not None else None
        self._warm_range = primary.warm_range if primary is not None else None
        self._window_range = self._cache_window_range()
        self.trim_row_cache_step()

    def apply_window_result(self, result: GalleryWindowResult) -> bool:
        """Publish one background-loaded window on the owning GUI thread."""

        was_pending = result.generation in self._pending_window_generations
        self.discard_window_requests((result.generation,))
        if not was_pending or result.error is not None:
            return False
        versioned = result.order_revision is not None
        if versioned and self._snapshot_revision is not None and result.collection_revision < self._snapshot_revision:
            return False
        if not versioned and (
            result.requested_revision > 0
            and result.requested_revision != self._collection_revision
            and result.collection_revision < self._collection_revision
        ):
            return False
        anchor_result = result.selection_anchor_result
        anchor_request_is_current = (
            versioned
            or result.requested_revision == self._collection_revision
            or result.collection_revision >= self._collection_revision
        )
        anchor_is_current = (
            anchor_request_is_current
            and self._anchor_result_matches_current(anchor_result)
            and result.generation >= self._selection_anchor_latest_result_generation
        )
        current_surface_demand = self._surface_demands.get(result.surface_id)
        if (
            result.purpose == "viewport"
            and int(result.demand_generation) > 0
            and current_surface_demand is None
        ):
            return False
        if (
            current_surface_demand is not None
            and not result.refresh_after_commit
            and result.demand_generation < current_surface_demand.generation
        ):
            relevant_rows = {
                row: dto
                for row, dto in result.rows.items()
                if self._row_is_currently_relevant(row)
            }
            if not relevant_rows and not anchor_is_current:
                return False
        else:
            relevant_rows = dict(result.rows)
        old_total = self._total_count
        new_total = max(0, int(result.total_count))
        old_revision = self._collection_revision
        order_changed = versioned and (self._order_revision != result.order_revision or old_total != new_total)
        revision_advanced = order_changed if versioned else result.collection_revision > old_revision
        relevant_rows = {row: dto for row, dto in relevant_rows.items() if 0 <= row < new_total}
        if order_changed and old_total > 0 and any(
            row not in relevant_rows and not (
                result.refresh_after_commit
                and any(start <= row < start + limit for start, limit in result.requested_ranges)
            )
            for first, last in self._visible_ranges_for_count(new_total)
            for row in range(first, last + 1)
        ):
            # A partial guard or explicit read must not replace the displayed
            # order before its visible rows are available at the same revision.
            self._request_commit_refresh(total_count=new_total)
            return False
        if (
            order_changed and old_total > 0 and new_total > 0
            and callable(getattr(self._asset_query_service, "find_gallery_asset_positions", None))
        ):
            known_assets = set(result.tracked_rows)
            known_assets.update((dto.abs_path, dto.id) for dto in relevant_rows.values())
            if anchor_is_current and anchor_result is not None and anchor_result.dto is not None:
                known_assets.add((anchor_result.dto.abs_path, anchor_result.dto.id))
            if not self._tracked_assets().issubset(known_assets):
                # A scroll, selection, or SQLite write can race with a queued
                # refresh. Keep the old rows until their identities are resolved.
                self._request_commit_refresh(total_count=new_total)
                return False
        retry_inflight_before_revision = self._selection_anchor_retry_inflight
        if revision_advanced:
            self._cancel_selection_anchor_retry()

        anchor_state_changed = False
        request_anchor_followup = False
        schedule_anchor_retry_attempt: int | None = None
        if anchor_is_current and anchor_result is not None:
            self._selection_anchor_latest_result_generation = result.generation
            if anchor_result.status == "resolved":
                self._cancel_selection_anchor_retry()
                if anchor_result.row is not None and anchor_result.dto is not None:
                    resolved_row = int(anchor_result.row)
                    relevant_rows[resolved_row] = anchor_result.dto
                    self._pinned_row = resolved_row
                    self._selection_anchor = GallerySelectionAnchor(
                        path=anchor_result.anchor.path,
                        asset_id=anchor_result.anchor.asset_id,
                        previous_row=resolved_row,
                        selection_version=anchor_result.anchor.selection_version,
                    )
                    anchor_state_changed = self._selection_anchor_status != "resolved"
                    anchor_state_changed = (
                        anchor_state_changed
                        or anchor_result.anchor.previous_row != resolved_row
                    )
                    self._publish_selection_anchor_status(
                        "resolved",
                        generation=result.generation,
                        collection_revision=result.collection_revision,
                        row=resolved_row,
                        elapsed_ms=anchor_result.elapsed_ms,
                    )
            elif anchor_result.status in {"retry", "missing"}:
                self._pinned_row = None
                anchor_state_changed = self._selection_anchor_status != anchor_result.status
                self._publish_selection_anchor_status(
                    anchor_result.status,
                    generation=result.generation,
                    collection_revision=result.collection_revision,
                    row=None,
                    elapsed_ms=anchor_result.elapsed_ms,
                )
                if anchor_result.status == "missing":
                    self._cancel_selection_anchor_retry()
                else:
                    if result.purpose == "selection_anchor_retry":
                        inflight = (
                            self._selection_anchor_retry_inflight
                            or retry_inflight_before_revision
                        )
                        completed_attempt = int(
                            result.selection_anchor_retry_attempt
                        )
                        if (
                            inflight is not None
                            and inflight.anchor == anchor_result.anchor
                            and inflight.attempt == completed_attempt
                        ):
                            self._selection_anchor_retry_inflight = None
                            schedule_anchor_retry_attempt = (
                                1 if revision_advanced else completed_attempt + 1
                            )
                    elif (
                        self._selection_anchor_retry_ticket is None
                        and self._selection_anchor_retry_inflight is None
                    ):
                        schedule_anchor_retry_attempt = 1
        elif revision_advanced and self._selection_anchor is not None:
            # This request predates the current selection. Do not attach the
            # current path to a stale numeric row while its own request catches up.
            self._pinned_row = None
            anchor_state_changed = self._selection_anchor_status != "pending"
            request_anchor_followup = anchor_state_changed
            self._publish_selection_anchor_status(
                "pending",
                generation=result.generation,
                collection_revision=result.collection_revision,
                row=None,
                elapsed_ms=0.0,
            )
        old_rows = self._row_cache
        changed_rows = {row for row, dto in relevant_rows.items() if old_rows.get(row) != dto}
        destinations: dict[AssetIdentity, int] = {}
        if order_changed:
            destinations.update(
                (identity, row) for identity, row in result.tracked_rows.items()
                if row is not None and 0 <= row < new_total
            )
            destinations.update(((dto.abs_path, dto.id), row) for row, dto in relevant_rows.items())

        def set_count(count: int) -> None:
            self._total_count = count

        def publish_rows() -> None:
            if order_changed or (not versioned and old_revision > 0 and revision_advanced):
                self._row_cache = OrderedDict()
                self._retained_identities = {
                    row: identity for identity, row in destinations.items() if row not in relevant_rows
                }
            for row, dto in relevant_rows.items():
                self._row_cache[row] = old_rows.get(row, dto) if row not in changed_rows else dto
                self._row_cache.move_to_end(row)
            if versioned:
                self._snapshot_revision = result.collection_revision
                self._order_revision = result.order_revision
                self._collection_revision = result.collection_revision
            else:
                self._collection_revision = max(self._collection_revision, result.collection_revision)

        if order_changed and self._window_publisher is not None:
            self._window_publisher(new_total, destinations, set_count, publish_rows)
        else:
            set_count(new_total)
            publish_rows()
        self.trim_row_cache_step()
        self._window_range = self._cache_window_range()
        loaded_rows = sorted(self._pending_row_loads.intersection(self._row_cache))
        completed_pending_rows = {
            row
            for row in self._pending_row_loads
            if row in self._row_cache
            or row >= self._total_count
            or result.first <= row <= result.last
        }
        self._pending_row_loads.difference_update(completed_pending_rows)
        if result.backfill_queued > 0:
            self._thumbnail_backfill_pending = True

        if old_total != self._total_count:
            self.count_changed.emit(old_total, self._total_count)
        if versioned:
            source_changed = order_changed or anchor_state_changed or self._pinned_row in changed_rows
            if source_changed:
                self.window_published.emit(order_changed)
            for first, last in _contiguous_ranges(changed_rows):
                self.window_changed.emit(first, last)
            if source_changed:
                self.data_changed.emit()
        elif old_total != self._total_count:
            self.data_changed.emit()
        elif revision_advanced or anchor_state_changed:
            self.data_changed.emit()
            if relevant_rows:
                self.window_changed.emit(min(relevant_rows), max(relevant_rows))
        elif relevant_rows:
            self.window_changed.emit(min(relevant_rows), max(relevant_rows))
        for row in loaded_rows:
            self.row_loaded.emit(row)
        if request_anchor_followup and self._window_request_handler is not None:
            anchor = self._selection_anchor
            if anchor is not None:
                row = max(0, anchor.previous_row)
                self._request_async_chunk(
                    row,
                    row,
                    demand_generation=0,
                    priority=0,
                    request_backfill=False,
                )
        if schedule_anchor_retry_attempt is not None:
            self._schedule_selection_anchor_retry(schedule_anchor_retry_attempt)
        return True

    def _anchor_result_matches_current(
        self,
        result: GallerySelectionAnchorResult | None,
    ) -> bool:
        anchor = self._selection_anchor
        if anchor is None or result is None:
            return False
        if self._normalize_abs_key(anchor.path) != self._normalize_abs_key(result.anchor.path):
            return False
        if anchor.selection_version != result.anchor.selection_version:
            return False
        if anchor.asset_id and result.anchor.asset_id:
            return anchor.asset_id == result.anchor.asset_id
        return True

    def _publish_selection_anchor_status(
        self,
        status: str,
        *,
        generation: int,
        collection_revision: int,
        row: int | None,
        elapsed_ms: float,
    ) -> None:
        anchor = self._selection_anchor
        if anchor is None:
            return
        if status in {"resolved", "missing"}:
            self._cancel_selection_anchor_retry()
        self._selection_anchor_status = status
        self.selection_anchor_changed.emit(status, anchor, row)
        emit_detail_event(
            f"selection_anchor_{status}",
            generation=generation,
            asset_id=anchor.asset_id,
            collection_revision=int(collection_revision),
            elapsed_ms=round(float(elapsed_ms), 3),
        )

    def _schedule_selection_anchor_retry(self, attempt: int) -> None:
        anchor = self._selection_anchor
        if anchor is None or self._selection_anchor_status != "retry":
            return
        if attempt > len(self.ANCHOR_RETRY_DELAYS_MS):
            self._selection_anchor_retry_ticket = None
            self._selection_anchor_retry_inflight = None
            resolved_from_cache = self._resolve_selection_anchor_from_cache(
                missing_if_absent=False,
            )
            if not resolved_from_cache:
                self._pinned_row = None
                self._selection_anchor_status = "unresolved"
                self.selection_anchor_changed.emit(
                    "unresolved",
                    anchor,
                    None,
                )
            emit_detail_event(
                "selection_anchor_retry_exhausted",
                generation=self._request_generation,
                asset_id=anchor.asset_id,
                collection_revision=self._collection_revision,
                attempt=len(self.ANCHOR_RETRY_DELAYS_MS),
                resolved_from_cache=resolved_from_cache,
            )
            # The Session consumes the Store's coherent in-memory state from
            # data_changed. Exhaustion happens after apply_window_result has
            # already emitted its refresh, so publish this terminal transition.
            self.data_changed.emit()
            return

        active_ticket = (
            self._selection_anchor_retry_ticket
            or self._selection_anchor_retry_inflight
        )
        if (
            active_ticket is not None
            and active_ticket.anchor == anchor
            and active_ticket.collection_revision == self.collection_order_revision()
        ):
            return

        self._cancel_selection_anchor_retry()
        ticket = GallerySelectionAnchorRetryTicket(
            anchor=anchor,
            collection_revision=self.collection_order_revision(),
            attempt=attempt,
            delay_ms=self.ANCHOR_RETRY_DELAYS_MS[attempt - 1],
        )
        self._selection_anchor_retry_ticket = ticket
        self.selection_anchor_retry_requested.emit(ticket)

    def retry_selection_anchor(
        self,
        ticket: GallerySelectionAnchorRetryTicket,
    ) -> bool:
        """Submit a still-valid retry ticket without querying on the GUI thread."""

        if ticket != self._selection_anchor_retry_ticket:
            return False
        self._selection_anchor_retry_ticket = None
        anchor = self._selection_anchor
        if (
            anchor is None
            or anchor != ticket.anchor
            or self._selection_anchor_status != "retry"
            or self.collection_order_revision() != ticket.collection_revision
            or ticket.attempt < 1
            or ticket.attempt > len(self.ANCHOR_RETRY_DELAYS_MS)
        ):
            return False

        self._selection_anchor_retry_inflight = ticket
        submitted = self._request_async_chunk(
            max(0, anchor.previous_row),
            max(0, anchor.previous_row),
            demand_generation=0,
            priority=0,
            request_backfill=False,
            purpose="selection_anchor_retry",
            selection_anchor_retry_attempt=ticket.attempt,
        )
        if not submitted:
            self._selection_anchor_retry_inflight = None
        return submitted

    def _cancel_selection_anchor_retry(self) -> None:
        had_pending_ticket = self._selection_anchor_retry_ticket is not None
        self._selection_anchor_retry_ticket = None
        self._selection_anchor_retry_inflight = None
        if had_pending_ticket:
            self.selection_anchor_retry_requested.emit(None)

    def _resolve_selection_anchor_from_cache(self, *, missing_if_absent: bool) -> bool:
        anchor = self._selection_anchor
        if anchor is None:
            return False
        row = self.cached_row_for_path(anchor.path)
        dto = self._row_cache.get(row) if row is not None else None
        identity_mismatch = bool(
            dto is not None
            and anchor.asset_id
            and str(dto.id) != anchor.asset_id
        )
        if row is None or dto is None or identity_mismatch:
            if missing_if_absent:
                self._pinned_row = None
                self._cancel_selection_anchor_retry()
                self._selection_anchor_status = "missing"
                self.selection_anchor_changed.emit("missing", anchor, None)
            return False
        self._pinned_row = row
        self._cancel_selection_anchor_retry()
        self._selection_anchor = GallerySelectionAnchor(
            path=anchor.path,
            asset_id=anchor.asset_id or str(dto.id),
            previous_row=row,
            selection_version=anchor.selection_version,
        )
        self._selection_anchor_status = "resolved"
        self.selection_anchor_changed.emit("resolved", self._selection_anchor, row)
        return True

    def discard_window_requests(self, generations: Iterable[int]) -> None:
        """Forget queued requests canceled before their worker started."""

        discarded = tuple(int(item) for item in generations)
        self._pending_window_generations.difference_update(discarded)
        if self._latest_commit_refresh is not None and self._latest_commit_refresh[0] in discarded:
            self._latest_commit_refresh = None

    def cached_rows(self, first: int, last: int) -> list[tuple[int, AssetDTO]]:
        """Return cached rows only; never load or query."""

        return [
            (row, self._row_cache[row])
            for row in range(max(0, first), max(first, last) + 1)
            if row in self._row_cache
        ]

    def cached_row_for_path(self, path: Path) -> int | None:
        target = self._normalize_abs_key(path)
        for row, dto in self._row_cache.items():
            if self._normalize_abs_key(dto.abs_path) == target:
                return row
        for row, (asset_path, _asset_id) in self._retained_identities.items():
            if self._normalize_abs_key(asset_path) == target:
                return row
        return None

    def selection_anchor_status(self, path: Path) -> str | None:
        """Return the in-memory resolution state for *path* without querying."""

        anchor = self._selection_anchor
        if anchor is None:
            return None
        if self._normalize_abs_key(anchor.path) != self._normalize_abs_key(path):
            return None
        return self._selection_anchor_status

    def pin_path(
        self,
        path: Path,
        *,
        asset_id: str = "",
        previous_row: int | None = None,
    ) -> None:
        """Pin a path-stable selection anchor using only cached state."""

        self._cancel_selection_anchor_retry()
        self._selection_version += 1
        cached_row = self.cached_row_for_path(path)
        row = cached_row if cached_row is not None else previous_row
        if row is None:
            row = self._pinned_row if self._pinned_row is not None else -1
        anchor = GallerySelectionAnchor(
            path=Path(path),
            asset_id=str(asset_id),
            previous_row=int(row),
            selection_version=self._selection_version,
        )
        self._selection_anchor = anchor
        self._selection_anchor_status = "resolved" if cached_row is not None else "pending"
        self._pinned_row = cached_row if cached_row is not None else None
        self.selection_anchor_changed.emit(
            self._selection_anchor_status,
            anchor,
            cached_row,
        )

    def _request_async_window(
        self,
        first: int,
        last: int,
    ) -> None:
        if (
            self._window_request_handler is None
            or self._current_query is None
            or self._asset_query_service is None
        ):
            return
        root = self._active_root or self._library_root
        if root is None:
            return
        view_first, limit = self._compute_target_window_unbounded(first, last)
        self._request_async_chunk(
            view_first,
            view_first + limit - 1,
            demand_generation=0,
            priority=0,
        )

    def _visible_ranges_for_count(self, count: int | None) -> tuple[tuple[int, int], ...]:
        if count == 0:
            return ()
        ranges = tuple(demand.visible_range for demand in self._surface_demands.values())
        ranges = ranges or (self._visible_range or (0, self.INITIAL_VISIBLE_ROWS - 1),)
        if count is None:
            return ranges

        adjusted = []
        for first, last in ranges:
            if first >= count:
                first = max(0, count - (last - first + 1))
                last = count - 1
            elif last + 1 >= self._total_count and count > self._total_count:
                # Viewport demand was clipped to the old count. Load enough
                # rows to fill the same viewport when new slots become visible.
                last = max(last, first + self.INITIAL_VISIBLE_ROWS - 1)
            adjusted.append((first, min(last, count - 1)))
        return tuple(adjusted)

    def _request_commit_refresh(self, *, total_count: int | None = None) -> None:
        ranges = self._visible_ranges_for_count(total_count) or ((0, self.INITIAL_VISIBLE_ROWS - 1),)
        # Keep the primary surface's overscan and stage disjoint visible rows
        # in the same snapshot. Include explicit pending Detail row loads.
        windows = [self._compute_target_window_unbounded(*ranges[0])]
        for first, last in ranges[1:]:
            if not any(start <= first and last < start + limit for start, limit in windows):
                windows.append((first, last - first + 1))
        for row in sorted(self._pending_row_loads):
            if total_count is not None and row >= total_count:
                continue
            if not any(start <= row < start + limit for start, limit in windows):
                windows.append((row, 1))
        first, limit = windows[0]
        self._request_async_chunk(
            first, first + limit - 1, demand_generation=0, priority=0,
            refresh_after_commit=True, extra_ranges=tuple(windows[1:]),
        )

    def _request_async_chunk(
        self,
        first: int,
        last: int,
        *,
        demand_generation: int,
        priority: int,
        request_backfill: bool = True,
        purpose: str = "viewport",
        selection_anchor_retry_attempt: int = 0,
        surface_id: str = "gallery",
        refresh_after_commit: bool = False,
        extra_ranges: tuple[tuple[int, int], ...] = (),
    ) -> bool:
        if (
            self._window_request_handler is None
            or self._current_query is None
            or self._asset_query_service is None
        ):
            return False
        root = self._active_root or self._library_root
        if root is None:
            return False
        view_first = max(0, int(first))
        limit = max(0, int(last) - view_first + 1)
        if limit <= 0:
            return False
        self._request_generation += 1
        generation = self._request_generation
        self._pending_window_generations.add(generation)
        if refresh_after_commit:
            self._latest_commit_refresh = generation, ((view_first, limit), *extra_ranges)
        pending_sources = tuple(
            pending
            for pending in self._pending_moves
            if self._pending_source_matches_query(pending, self._current_query)
        )
        pending_insertions = tuple(
            self._pending_insertions_for_query(self._current_query, ())
        )
        self._window_request_handler(
            GalleryWindowRequest(
                generation=generation,
                root=Path(root),
                query=self._clone_query(self._current_query),
                query_service=self._asset_query_service,
                view_first=view_first,
                raw_first=view_first,
                limit=limit,
                pending_source_ids=frozenset(
                    str(pending.source_id)
                    for pending in pending_sources
                    if pending.source_id is not None
                ),
                pending_source_count=len(pending_sources),
                pending_source_assets=tuple(
                    (pending.source_abs, pending.source_id)
                    for pending in pending_sources
                    if pending.source_id is not None
                ),
                pending_insertions=pending_insertions,
                selection_anchor=self._selection_anchor,
                request_backfill=bool(request_backfill),
                collection_revision=self._collection_revision,
                demand_generation=int(demand_generation),
                priority=int(priority),
                purpose=(
                    "selection_anchor_retry"
                    if purpose == "selection_anchor_retry"
                    else "viewport"
                ),
                selection_anchor_retry_attempt=int(
                    selection_anchor_retry_attempt
                ),
                surface_id=str(surface_id),
                refresh_after_commit=refresh_after_commit,
                selection_generation=self._window_selection_generation,
                extra_ranges=extra_ranges,
                previous_order_revision=self._order_revision,
                tracked_assets=self._tracked_assets() if refresh_after_commit else frozenset(),
            )
        )
        if self._selection_anchor is not None:
            emit_detail_event(
                "selection_anchor_pending",
                generation=generation,
                asset_id=self._selection_anchor.asset_id,
                collection_revision=self._collection_revision,
                elapsed_ms=0.0,
            )
        return True

    def _row_is_currently_relevant(self, row: int) -> bool:
        if row == self._pinned_row:
            return True
        if row in self._pending_row_loads:
            return True
        if any(
            demand.warm_first <= row <= demand.warm_last
            or demand.full_guard_first <= row <= demand.full_guard_last
            for demand in self._surface_demands.values()
        ):
            return True
        if self._warm_range is None:
            return False
        return self._warm_range[0] <= row <= self._warm_range[1]

    def _row_is_critical(self, row: int) -> bool:
        return row == self._pinned_row or row in self._pending_row_loads or any(
            demand.full_guard_first <= row <= demand.full_guard_last
            for demand in self._surface_demands.values()
        )

    def row_cache_needs_trim(self) -> bool:
        max_items = MICRO_WARM_LIMIT + (1 if self._pinned_row is not None else 0)
        return len(self._row_cache) > max_items

    def trim_row_cache_step(
        self,
        *,
        max_items: int = 32,
        budget_ms: float = 1.0,
    ) -> bool:
        """Retire stale micro DTOs in bounded GUI-thread slices."""

        started = time.perf_counter()
        evicted = 0
        item_budget = max(1, int(max_items))
        cache_limit = MICRO_WARM_LIMIT + (1 if self._pinned_row is not None else 0)
        tracked = self._tracked_rows() if len(self._row_cache) > cache_limit else set()
        if len(self._row_cache) > cache_limit and self._retained_identities:
            self._retained_identities = {
                row: identity for row, identity in self._retained_identities.items() if row in tracked
            }
        while len(self._row_cache) > cache_limit:
            evict = next(
                (
                    row
                    for row in self._row_cache
                    if row != self._pinned_row and not self._row_is_currently_relevant(row)
                ),
                None,
            )
            if evict is None:
                evict = next(
                    (row for row in self._row_cache if not self._row_is_critical(row)),
                    None,
                )
            if evict is None:
                evict = next(
                    (row for row in self._row_cache if row != self._pinned_row),
                    None,
                )
            if evict is None:
                break
            dto = self._row_cache.pop(evict)
            if evict in tracked:
                self._retained_identities[evict] = (dto.abs_path, dto.id)
            evicted += 1
            if evicted >= item_budget:
                break
            if (time.perf_counter() - started) * 1000.0 >= max(0.0, budget_ms):
                break
        elapsed_ms = (time.perf_counter() - started) * 1000.0
        if evicted:
            emit_perf_event(
                "gallery_micro_trim",
                evicted=evicted,
                elapsed_ms=round(elapsed_ms, 3),
                cached_count=len(self._row_cache),
                remaining=max(0, len(self._row_cache) - cache_limit),
            )
        return len(self._row_cache) > cache_limit

    def _trim_row_cache(self) -> None:
        """Compatibility helper for callers/tests that require an eager trim."""

        while self.trim_row_cache_step():
            pass

    def _cache_window_range(self) -> tuple[int, int] | None:
        if not self._row_cache or self._total_count <= 0:
            return None
        rows = self._row_cache.keys()
        return min(rows), max(rows)

    def _cache_window_ranges(self) -> tuple[tuple[int, int], ...]:
        return _contiguous_ranges(self._row_cache)

    def pin_row(self, row: int) -> None:
        if row < 0 or row >= self._total_count:
            self._pinned_row = None
            self._selection_anchor = None
            self._selection_anchor_status = None
            self._cancel_selection_anchor_retry()
            return
        self._pinned_row = row
        self.ensure_row_loaded(row, emit_signals=True)
        dto = self._row_cache.get(row)
        if dto is not None:
            self.pin_path(dto.abs_path, asset_id=str(dto.id), previous_row=row)

    def _record_scan_rows(self, scan_root: Path, rows: List[dict]) -> bool:
        """Record ready batch rows and defer the visible-window refresh."""

        if not rows or self._current_query is None or self._active_root is None:
            return False
        mapped_entries = self._map_scan_rows_to_active_entries(scan_root, rows)
        if not mapped_entries:
            return False

        self._pending_scan_rels.update(view_rel for view_rel, _row in mapped_entries)
        self._pending_scan_refresh = True
        return True

    def handle_scan_batch(self, batch: object) -> None:
        """Consume an explicit ready-only scan batch without depending on legacy chunks."""

        if self.record_scan_batch(batch):
            self.flush_pending_scan_refresh()

    def record_scan_batch(self, batch: object) -> bool:
        """Record a ready-only scan batch and defer any GUI refresh."""

        rows = getattr(batch, "rows", None)
        root = getattr(batch, "root", None)
        job_id = str(getattr(batch, "job_id", "") or "")
        is_thumbnail_backfill = job_id.startswith("thumbnail-backfill:")
        revision = getattr(batch, "collection_revision", None)
        if root is None:
            return False
        finished_active_backfill = is_thumbnail_backfill and self.finish_thumbnail_backfill(Path(root))
        if not rows:
            if (
                finished_active_backfill
                and self._window_request_handler is None
                and not self._pending_scan_rels
            ):
                self._pending_scan_refresh = False
            return False
        recorded = self._record_scan_rows(Path(root), list(rows))
        if recorded and self._window_request_handler is None and isinstance(revision, int):
            self._collection_revision = max(self._collection_revision, revision)
        return recorded

    def finish_thumbnail_backfill(self, root: Path) -> bool:
        """Release the current selection's backfill requests after a terminal event."""

        if not self._library_roots_match(root, self._active_root or self._library_root):
            return False
        self._thumbnail_backfill_windows.clear()
        self._thumbnail_backfill_pending = False
        return True

    def handle_scan_finished(self, root: Path, success: bool) -> None:
        if not success or self._current_query is None or self._active_root is None:
            return
        if not self._scan_root_matches_active_root(root):
            return
        self._pending_scan_refresh = True
        self.flush_pending_scan_refresh()

    def flush_pending_scan_refresh(self) -> None:
        """Refresh the visible window after recorded scan/backfill rows."""

        pending = self._pending_scan_refresh
        self._pending_scan_refresh = False
        self._pending_scan_rels.clear()
        if not pending or self._current_query is None:
            return
        if self._window_request_handler is not None:
            self._request_commit_refresh()
            return
        first, last = self._visible_range or (0, self.INITIAL_VISIBLE_ROWS - 1)
        self._reload_window_for_visible_range(
            first,
            last,
            emit_signals=True,
            emit_source_changed=True,
        )

    def _load_initial_window(self) -> None:
        visible_last = max(0, self.INITIAL_VISIBLE_ROWS - 1)
        self._visible_range = (0, visible_last)
        self._reload_window_for_visible_range(0, visible_last, emit_signals=False)

    def _reload_window_for_visible_range(
        self,
        first: int,
        last: int,
        *,
        emit_signals: bool,
        emit_source_changed: bool = False,
    ) -> None:
        if self._current_query is None:
            return
        request_generation = self._request_generation + 1
        self._request_generation = request_generation

        fetch_result = self._fetch_window_for_visible_range(first, last)
        new_total = fetch_result[0]
        if new_total <= 0:
            queued_backfill = self._request_visible_thumbnail_backfill(first, last)
            if new_total <= 0:
                old_total = self._total_count
                if queued_backfill > 0 or self._thumbnail_backfill_pending:
                    self._row_cache.clear()
                    self._total_count = 0
                    self._window_range = None
                    self._visible_range = (first, last)
                    self._pinned_row = None
                else:
                    self._reset_window_state()
                if emit_signals and old_total != 0:
                    self.count_changed.emit(old_total, 0)
                    self.data_changed.emit()
                return

        first = max(0, min(first, new_total - 1))
        last = max(first, min(last, new_total - 1))
        _new_total, window_first, window_last, fetched_rows, collection_revision = fetch_result
        if window_last < window_first:
            window_first, window_last = self._compute_target_window(first, last, new_total)
        if request_generation != self._request_generation:
            return

        old_total = self._total_count
        previous_cache = self._row_cache
        new_cache = dict(fetched_rows)
        pending_insertions = (
            self._pending_insertions_for_query(self._current_query, new_cache.values())
            if self._current_query is not None
            else []
        )
        for offset, dto in enumerate(pending_insertions):
            new_cache[new_total - len(pending_insertions) + offset] = dto

        pinned_row = self._pinned_row
        if pinned_row is not None and pinned_row not in new_cache and 0 <= pinned_row < new_total:
            pinned_dto = previous_cache.get(pinned_row)
            if pinned_dto is None:
                pinned_dto = self._fetch_single_row(pinned_row)
            if pinned_dto is not None:
                new_cache[pinned_row] = pinned_dto

        self._row_cache = OrderedDict(sorted(new_cache.items()))
        self._total_count = new_total
        self._window_range = (window_first, window_last)
        self._visible_range = (first, last)
        self._pending_scan_refresh = False
        self._pending_scan_rels.clear()
        self._collection_revision = max(self._collection_revision + 1, collection_revision)

        if emit_signals:
            if old_total != new_total:
                self.count_changed.emit(old_total, new_total)
                emit_source_changed = True
            if emit_source_changed:
                self.data_changed.emit()
            self.window_changed.emit(window_first, window_last)
            if pinned_row is not None and pinned_row not in fetched_rows and pinned_row in self._row_cache:
                self.window_changed.emit(pinned_row, pinned_row)

        if self._request_visible_thumbnail_backfill(first, last) > 0:
            self._pending_scan_refresh = True

    def flush_pending_thumbnail_backfill(self) -> bool:
        """Reload the visible window after queued stale thumbnail backfill work."""

        if not self._thumbnail_backfill_pending:
            return False
        if self._visible_range is None or self._current_query is None:
            self._thumbnail_backfill_pending = False
            return False
        first, last = self._visible_range
        if self._window_request_handler is not None:
            self._request_async_window(first, last)
            return True
        self._reload_window_for_visible_range(
            first,
            last,
            emit_signals=True,
            emit_source_changed=True,
        )
        pending_check = getattr(self._asset_query_service, "thumbnail_backfill_pending", None)
        still_pending = bool(pending_check()) if callable(pending_check) else False
        if not still_pending:
            self._thumbnail_backfill_pending = False
        return still_pending

    def _fetch_window_for_visible_range(
        self,
        first: int,
        last: int,
    ) -> tuple[int, int, int, Dict[int, AssetDTO], int]:
        if self._current_query is None:
            return 0, 0, -1, {}, self._collection_revision

        active_root = self._active_root or self._library_root
        if active_root is None or self._asset_query_service is None:
            return 0, 0, -1, {}, self._collection_revision

        read_window = getattr(self._asset_query_service, "read_query_asset_window", None)
        if callable(read_window):
            window_first, window_limit = self._compute_target_window_unbounded(first, last)
            raw_window_first = self._pending_adjusted_raw_offset_for_view_offset(
                self._current_query,
                window_first,
            )
            try:
                window = read_window(
                    active_root,
                    self._current_query,
                    raw_window_first,
                    window_limit,
                )
            except Exception as exc:
                emit_perf_event(
                    "gallery_window_fetch_failed",
                    first=window_first,
                    last=window_first + max(0, window_limit) - 1,
                    error=type(exc).__name__,
                )
                return self._total_count, window_first, window_first + max(0, window_limit) - 1, {}, self._collection_revision
            pending_source_count = self._pending_source_count_for_query(
                self._current_query
            )
            extra_limit = pending_source_count if pending_source_count > 0 else 0
            if extra_limit > 0:
                try:
                    window = read_window(
                        active_root,
                        self._current_query,
                        raw_window_first,
                        window_limit + extra_limit,
                    )
                except Exception:
                    pass
            rows = self._rows_to_dtos(window_first, window.rows)
            total_count = self._pending_adjusted_total_count(
                window.total_count,
                self._current_query,
                rows.values(),
            )
            fetched_last = window_first + len(window.rows) - 1
            if not rows and window.total_count > 0:
                fetched_last = window_first + max(0, window_limit) - 1
            return (
                total_count,
                window_first,
                min(max(window_first, fetched_last), max(0, total_count - 1)),
                rows,
                window.collection_revision,
            )

        count_query = self._count_query(self._current_query)
        new_total = self._pending_adjusted_total_count(
            self._asset_query_service.count_query_assets(count_query),
            count_query,
            (),
        )
        if new_total <= 0:
            return 0, 0, -1, {}, self._collection_revision
        bounded_first = max(0, min(first, new_total - 1))
        bounded_last = max(bounded_first, min(last, new_total - 1))
        window_first, window_last = self._compute_target_window(
            bounded_first,
            bounded_last,
            new_total,
        )
        return (
            new_total,
            window_first,
            window_last,
            self._fetch_rows(window_first, window_last),
            self._collection_revision + 1,
        )

    def _compute_target_window_unbounded(self, first: int, last: int) -> tuple[int, int]:
        first = max(0, first)
        last = max(first, last)
        visible_count = max(1, last - first + 1)
        target_size = min(
            self.MAX_WINDOW_SIZE,
            max(self.MIN_WINDOW_SIZE, visible_count * self.WINDOW_MULTIPLIER),
        )
        if visible_count >= target_size:
            return first, target_size

        lookbehind = visible_count * self.LOOKBEHIND_SCREENS
        window_first = max(0, first - lookbehind)
        return window_first, target_size

    def _compute_target_window(self, first: int, last: int, total_count: int) -> tuple[int, int]:
        visible_count = max(1, last - first + 1)
        target_size = min(
            self.MAX_WINDOW_SIZE,
            max(self.MIN_WINDOW_SIZE, visible_count * self.WINDOW_MULTIPLIER),
        )
        if visible_count >= target_size:
            window_first = max(0, min(first, total_count - 1))
            window_last = min(total_count - 1, window_first + target_size - 1)
            if window_last - window_first + 1 < target_size:
                window_first = max(0, window_last - target_size + 1)
            return window_first, window_last

        lookbehind = visible_count * self.LOOKBEHIND_SCREENS
        lookahead = visible_count * self.LOOKAHEAD_SCREENS

        window_first = max(0, first - lookbehind)
        window_last = min(total_count - 1, last + lookahead)
        current_size = max(0, window_last - window_first + 1)
        deficit = max(0, target_size - current_size)
        if deficit > 0:
            extend_ahead = min(total_count - 1 - window_last, deficit)
            window_last += extend_ahead
            deficit -= extend_ahead
            if deficit > 0:
                window_first = max(0, window_first - deficit)
        if window_last - window_first + 1 > self.MAX_WINDOW_SIZE:
            window_last = min(total_count - 1, window_first + self.MAX_WINDOW_SIZE - 1)
        return window_first, window_last

    def _window_needs_reload(self, first: int, last: int) -> bool:
        if self._window_range is None:
            return True

        window_first, window_last = self._window_range
        if first < window_first or last > window_last:
            return True

        window_size = max(1, window_last - window_first + 1)
        margin = max(1, int(window_size * self.HYSTERESIS_RATIO))
        safe_first = window_first + margin
        safe_last = window_last - margin
        if first < safe_first or last > safe_last:
            return True

        for row in range(first, last + 1):
            if row == self._pinned_row:
                continue
            if row not in self._row_cache:
                return True
        return False

    def _fetch_rows(self, first: int, last: int) -> Dict[int, AssetDTO]:
        if self._current_query is None or last < first:
            return {}

        pending_source_count = self._pending_source_count_for_query(self._current_query)
        raw_first = self._pending_adjusted_raw_offset_for_view_offset(
            self._current_query,
            first,
        )
        query = self._slice_query(
            self._current_query,
            raw_first,
            last - first + 1 + pending_source_count,
        )
        validate_paths = self._should_validate_paths(self._current_query)
        rows: Dict[int, AssetDTO] = {}
        active_root = self._active_root or self._library_root
        if active_root is None or self._asset_query_service is None:
            return {}
        try:
            rows = self._rows_to_dtos(
                first,
                self._asset_query_service.read_query_asset_rows(active_root, query),
                active_root=active_root,
                validate_paths=validate_paths,
            )
        except Exception as exc:
            emit_perf_event(
                "gallery_window_fetch_failed",
                first=first,
                last=last,
                error=type(exc).__name__,
            )
            return {}
        return rows

    def _rows_to_dtos(
        self,
        first: int,
        raw_rows: Iterable[dict],
        *,
        active_root: Path | None = None,
        validate_paths: bool | None = None,
    ) -> Dict[int, AssetDTO]:
        rows: Dict[int, AssetDTO] = {}
        root = active_root or self._active_root or self._library_root
        if root is None:
            return rows
        if validate_paths is None:
            validate_paths = (
                self._current_query is not None
                and self._should_validate_paths(self._current_query)
            )
        for offset, row in enumerate(raw_rows):
            view_rel = row.get("rel") if isinstance(row, dict) else None
            if not isinstance(view_rel, str) or not view_rel:
                continue
            if self._scan_row_is_thumbnail(view_rel, row):
                continue
            dto = self._scan_row_to_dto(root, view_rel, row)
            if dto is None:
                continue
            if validate_paths and not self._path_exists_cached(dto.abs_path):
                continue
            if self._dto_matches_pending_source(dto):
                continue
            row_index = first + len(rows)
            rows[row_index] = dto
        return rows

    def _fetch_single_row(self, row: int) -> Optional[AssetDTO]:
        if self._current_query is None or row < 0:
            return None
        fetched = self._fetch_rows(row, row)
        return fetched.get(row)

    def _request_visible_thumbnail_backfill(self, first: int, last: int) -> int:
        if self._current_query is None or self._asset_query_service is None:
            return 0
        active_root = self._active_root or self._library_root
        if active_root is None:
            return 0
        window_first, window_limit = self._compute_target_window_unbounded(first, last)
        request_key = (window_first, window_limit)
        window_end = window_first + window_limit
        for requested_first, requested_limit in self._thumbnail_backfill_windows:
            if requested_first <= window_first and requested_first + requested_limit >= window_end:
                return 0
        if request_key in self._thumbnail_backfill_windows:
            return 0
        request_backfill = getattr(self._asset_query_service, "request_thumbnail_backfill", None)
        if not callable(request_backfill):
            return 0
        self._thumbnail_backfill_windows.add(request_key)
        try:
            queued = int(request_backfill(active_root, self._current_query, window_first, window_limit) or 0)
            if queued > 0:
                self._thumbnail_backfill_pending = True
                self.thumbnail_backfill_scheduled.emit()
            return queued
        except Exception as exc:
            self._thumbnail_backfill_windows.discard(request_key)
            emit_perf_event(
                "gallery_thumbnail_backfill_failed",
                first=window_first,
                limit=window_limit,
                error=type(exc).__name__,
            )
            return 0

    def _ensure_row_loaded(self, row: int, *, emit_signals: bool) -> None:
        if row in self._row_cache:
            return
        dto = self._fetch_single_row(row)
        if dto is None:
            return
        self._row_cache[row] = dto
        if emit_signals:
            self.window_changed.emit(row, row)

    def _map_scan_rows_to_active_entries(self, scan_root: Path, chunk: List[dict]) -> list[tuple[str, dict]]:
        if self._active_root is None:
            return []
        try:
            scan_root_resolved = scan_root.resolve()
            view_root_resolved = self._active_root.resolve()
        except OSError:
            return []

        is_direct_match = scan_root_resolved == view_root_resolved
        is_scan_parent = scan_root_resolved in view_root_resolved.parents
        is_scan_child = view_root_resolved in scan_root_resolved.parents
        if not (is_direct_match or is_scan_parent or is_scan_child):
            return []

        mapped: list[tuple[str, dict]] = []
        for row in chunk:
            raw_rel = row.get("rel")
            if not isinstance(raw_rel, str) or not raw_rel:
                continue
            view_rel = self._resolve_view_rel(
                raw_rel,
                scan_root_resolved,
                view_root_resolved,
            )
            if view_rel:
                mapped.append((view_rel, row))
        return mapped

    def _window_rel_intersects_pending_scan(self, first: int, last: int) -> bool:
        if not self._pending_scan_rels:
            return False
        for row in range(first, last + 1):
            dto = self._row_cache.get(row)
            if dto is None:
                continue
            if dto.rel_path.as_posix() in self._pending_scan_rels:
                return True
        return False

    def _scan_root_matches_active_root(self, scan_root: Path) -> bool:
        if self._active_root is None:
            return False
        try:
            scan_root_resolved = scan_root.resolve()
            view_root_resolved = self._active_root.resolve()
        except OSError:
            return False
        return (
            scan_root_resolved == view_root_resolved
            or scan_root_resolved in view_root_resolved.parents
            or view_root_resolved in scan_root_resolved.parents
        )

    def _resolve_view_rel(
        self,
        raw_rel: str,
        scan_root: Path,
        view_root: Path,
    ) -> Optional[str]:
        for candidate in self._scan_row_abs_path_candidates(raw_rel, scan_root):
            try:
                return candidate.relative_to(view_root).as_posix()
            except ValueError:
                continue
        return None

    def _scan_row_abs_path_candidates(
        self,
        raw_rel: str,
        scan_root: Path,
    ) -> list[Path]:
        candidates: list[Path] = []
        if self._library_root is not None:
            library_candidate = self._library_root.resolve() / raw_rel
            scan_candidate = scan_root / raw_rel
            if _path_is_relative_to(library_candidate, scan_root):
                candidates.extend([library_candidate, scan_candidate])
            else:
                candidates.extend([scan_candidate, library_candidate])
        else:
            candidates.append(scan_root / raw_rel)

        unique: list[Path] = []
        seen: set[str] = set()
        for candidate in candidates:
            key = os.path.normcase(str(candidate))
            if key in seen:
                continue
            seen.add(key)
            unique.append(candidate)
        return unique

    def _geotagged_asset_to_dto(self, asset: object, library_root: Path) -> Optional[AssetDTO]:
        return _geotagged_asset_to_dto_fn(asset, library_root)

    def _scan_row_to_dto(
        self,
        view_root: Path,
        view_rel: str,
        row: dict,
    ) -> Optional[AssetDTO]:
        return _scan_row_to_dto_fn(view_root, view_rel, row)

    @staticmethod
    def _normalize_abs_key(path: Path) -> str:
        return os.path.normcase(os.path.abspath(os.fspath(path)))

    @staticmethod
    def _normalize_rel_key(path: Path) -> str:
        return os.path.normcase(Path(path).as_posix())

    def _resolve_abs_path(self, rel_path: Path) -> Path:
        return _resolve_abs_path_fn(rel_path, self._library_root)

    def _path_exists_cached(self, path: Path) -> bool:
        return self._path_cache.exists_cached(path)

    def _should_validate_paths(self, query: AssetQuery) -> bool:
        return _should_validate_paths_fn(query, self._library_root)

    def _is_legacy_thumb_path(self, rel_path: Path) -> bool:
        return _is_legacy_thumb_path_fn(rel_path)

    def _scan_row_is_thumbnail(self, rel: str, row: dict) -> bool:
        return _scan_row_is_thumbnail_fn(rel, row)

    def _should_include_pending(self, pending: _PendingMove, query: AssetQuery) -> bool:
        return _should_include_pending_fn(pending, query)

    def _pending_source_matches_query(self, pending: _PendingMove, query: AssetQuery) -> bool:
        return _pending_source_matches_query_fn(pending, query)

    def _pending_source_count_for_query(self, query: AssetQuery) -> int:
        return sum(
            1
            for pending in self._pending_moves
            if self._pending_source_matches_query(pending, query)
        )

    def _pending_source_rows_for_query(self, query: AssetQuery) -> list[int]:
        if self._asset_query_service is None or not self._pending_moves:
            return []
        find_row_by_path = getattr(self._asset_query_service, "find_row_by_path", None)
        if not callable(find_row_by_path):
            return []
        rows: list[int] = []
        for pending in self._pending_moves:
            if not self._pending_source_matches_query(pending, query):
                continue
            raw_row = find_row_by_path(query, pending.source_abs)
            if raw_row is None:
                raw_row = find_row_by_path(query, pending.source_library_rel)
            if raw_row is not None:
                rows.append(int(raw_row))
        return sorted(set(rows))

    def _pending_adjusted_raw_offset_for_view_offset(
        self,
        query: AssetQuery,
        view_offset: int,
    ) -> int:
        return raw_offset_for_view_offset(
            max(0, int(view_offset)), tuple(self._pending_source_rows_for_query(query)),
        )

    def _pending_adjusted_view_row_for_raw_row(
        self,
        query: AssetQuery,
        raw_row: int,
    ) -> int:
        hidden_before = sum(
            1
            for source_row in self._pending_source_rows_for_query(query)
            if source_row < raw_row
        )
        return max(0, int(raw_row) - hidden_before)

    def _pending_adjusted_total_count(
        self,
        raw_total_count: int,
        query: AssetQuery,
        existing_rows: Iterable[AssetDTO],
    ) -> int:
        pending_sources = self._pending_source_count_for_query(query)
        pending_insertions = len(
            self._pending_insertions_for_query(query, existing_rows)
        )
        return max(0, int(raw_total_count) - pending_sources) + pending_insertions

    def _pending_insertions_for_query(
        self,
        query: AssetQuery,
        existing_rows: Iterable[AssetDTO],
    ) -> list[AssetDTO]:
        if not self._pending_moves:
            return []
        existing_keys: set[str] = set()
        for dto in existing_rows:
            existing_keys.update(self._dto_destination_keys(dto, include_id=True))
        inserted: list[AssetDTO] = []
        for pending in self._pending_moves:
            if not self._should_include_pending(pending, query):
                continue
            dto = pending.dto
            pending_keys = self._pending_destination_keys(pending, include_id=True)
            if existing_keys.intersection(pending_keys):
                continue
            inserted.append(dto)
            existing_keys.update(pending_keys)
        return inserted

    def _dto_matches_pending_source(self, dto: AssetDTO) -> bool:
        if not self._pending_paths:
            return False
        dto_abs_key = self._normalize_abs_key(dto.abs_path)
        dto_rel_key = self._normalize_rel_key(self._rel_path_for_abs(dto.abs_path))
        dto_fallback_rel_key = self._normalize_rel_key(dto.rel_path)
        dto_id = str(dto.id) if dto.id else None
        return any(
            not self._dto_matches_pending_destination(dto, pending)
            and (
                dto_abs_key == self._normalize_abs_key(pending.source_abs)
                or dto_rel_key == self._normalize_rel_key(pending.source_library_rel)
                or dto_fallback_rel_key == self._normalize_rel_key(
                    pending.source_library_rel
                )
                or (
                    dto_id is not None
                    and pending.source_id is not None
                    and dto_id == pending.source_id
                )
            )
            for pending in self._pending_moves
        )

    def _dto_matches_pending_destination(
        self,
        dto: AssetDTO,
        pending: _PendingMove,
    ) -> bool:
        return bool(
            self._dto_destination_keys(dto).intersection(
                self._pending_destination_keys(pending)
            )
        )

    def _dto_destination_keys(
        self,
        dto: AssetDTO,
        *,
        include_id: bool = False,
    ) -> set[str]:
        keys = {
            f"abs:{self._normalize_abs_key(dto.abs_path)}",
            f"rel:{self._normalize_rel_key(self._rel_path_for_abs(dto.abs_path))}",
            f"rel:{self._normalize_rel_key(dto.rel_path)}",
        }
        if include_id and dto.id:
            keys.add(f"id:{dto.id}")
        return keys

    def _pending_destination_keys(
        self,
        pending: _PendingMove,
        *,
        include_id: bool = False,
    ) -> set[str]:
        keys = {
            f"abs:{self._normalize_abs_key(pending.destination_abs)}",
            f"rel:{self._normalize_rel_key(pending.destination_rel)}",
        }
        if include_id and pending.dto.id:
            keys.add(f"id:{pending.dto.id}")
        return keys

    def _album_path_for_root(self, root: Path) -> str:
        if self._library_root is None:
            return root.name
        try:
            rel = root.resolve().relative_to(self._library_root.resolve())
        except (OSError, ValueError):
            try:
                rel = root.relative_to(self._library_root)
            except ValueError:
                return root.name
        return rel.as_posix()

    @staticmethod
    def _album_path_for_rel(rel_path: Path) -> str:
        parent = rel_path.parent
        rel = parent.as_posix()
        return "" if rel == "." else rel

    def _rel_path_for_abs(self, path: Path) -> Path:
        if self._library_root is None:
            return Path(path.name)
        try:
            return path.resolve().relative_to(self._library_root.resolve())
        except (OSError, ValueError):
            try:
                return path.relative_to(self._library_root)
            except ValueError:
                return Path(path.name)

    def _slice_query(self, query: AssetQuery, offset: int, limit: int) -> AssetQuery:
        sliced = self._clone_query(query)
        sliced.offset = offset
        sliced.limit = max(0, limit)
        return sliced

    def _count_query(self, query: AssetQuery) -> AssetQuery:
        counted = self._clone_query(query)
        counted.limit = None
        counted.offset = 0
        return counted

    @staticmethod
    def _clone_query(query: AssetQuery) -> AssetQuery:
        return copy.deepcopy(query)

    def _iter_cached_rows(self) -> List[tuple[int, AssetDTO]]:
        return sorted(self._row_cache.items(), key=lambda item: item[0])

    def _reset_window_state(
        self,
        *,
        clear_pending: bool = False,
        preserve_selection_anchor: bool = False,
    ) -> None:
        preserved_anchor = (
            self._selection_anchor if preserve_selection_anchor else None
        )
        self._cancel_selection_anchor_retry()
        self._selection_version += 1
        self._selection_anchor_latest_result_generation = 0
        self._row_cache.clear()
        self._retained_identities.clear()
        self._total_count = 0
        self._window_range = None
        self._visible_range = None
        self._warm_range = None
        self._surface_demands.clear()
        self._pinned_row = None
        self._selection_anchor = (
            GallerySelectionAnchor(
                path=preserved_anchor.path,
                asset_id=preserved_anchor.asset_id,
                previous_row=preserved_anchor.previous_row,
                selection_version=self._selection_version,
            )
            if preserved_anchor is not None
            else None
        )
        self._selection_anchor_status = (
            "pending" if self._selection_anchor is not None else None
        )
        self._path_cache.clear()
        if clear_pending:
            self._pending_moves.clear()
            self._pending_paths.clear()
        self._pending_scan_refresh = False
        self._pending_scan_rels.clear()
        self._thumbnail_backfill_windows.clear()
        self._thumbnail_backfill_pending = False
        self._pending_row_loads.clear()
        self._pending_window_generations.clear()
        self._latest_commit_refresh = None
        self._window_selection_generation += 1
        self._snapshot_revision = None
        self._order_revision = None
        self._demand_generation = 0
        self._collection_revision += 1
        self._request_generation += 1
        if self._selection_anchor is not None:
            self.selection_anchor_changed.emit(
                "pending",
                self._selection_anchor,
                None,
            )

    @classmethod
    def _library_roots_match(
        cls,
        first: Path | None,
        second: Path | None,
    ) -> bool:
        if first is None or second is None:
            return first is second
        return cls._normalize_abs_key(Path(first)) == cls._normalize_abs_key(
            Path(second)
        )
