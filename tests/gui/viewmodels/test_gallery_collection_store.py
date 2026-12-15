from __future__ import annotations

import threading
import time
from datetime import datetime, timedelta
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace

from PIL import Image
import pytest
from PySide6.QtCore import QTimer
from PySide6.QtGui import QImage

from iPhoto.config import RECENTLY_DELETED_DIR_NAME
from iPhoto.domain.models import Asset, MediaType
from iPhoto.domain.models.query import AssetQuery, WindowResult
from iPhoto.gui.gallery_demand import MICRO_QUERY_CHUNK, MICRO_WARM_LIMIT, build_viewport_demand
from iPhoto.gui.ui.media import MediaSelectionSession, MediaSelectionState
from iPhoto.gui.viewmodels.asset_dto_converter import scan_row_to_dto
from iPhoto.gui.viewmodels.gallery_collection_store import GalleryCollectionStore
from iPhoto.gui.viewmodels.gallery_window_loader import (
    GallerySelectionAnchor,
    GallerySelectionAnchorResult,
    GallerySelectionAnchorRetryTicket,
    GalleryWindowLoader,
    GalleryWindowRequest,
    GalleryWindowResult,
    _GalleryWindowSignals,
    _GalleryWindowWorker,
)
from iPhoto.library.runtime_controller import GeotaggedAsset


class _FakeQueryService:
    def __init__(self, assets, *, library_root: Path = Path(".")):
        self.assets = list(assets)
        self.library_root = library_root
        self.read_calls: list[tuple[int, int | None]] = []
        self.count_calls = 0
        self.row_lookup_calls: list[Path] = []

    def count_query_assets(self, query: AssetQuery):
        self.count_calls += 1
        return len(self._matching_assets(query))

    def read_query_asset_rows(self, root: Path, query: AssetQuery):
        self.read_calls.append((query.offset, query.limit))
        matching = self._matching_assets(query)
        offset = query.offset
        limit = query.limit if query.limit is not None else len(self.assets)
        return [
            self._row_for_asset(asset, root)
            for asset in matching[offset : offset + limit]
        ]

    def read_query_asset_window(
        self,
        root: Path,
        query: AssetQuery,
        first: int,
        limit: int,
    ):
        self.read_calls.append((first, limit))
        matching = self._matching_assets(query)
        rows = [
            self._row_for_asset(asset, root)
            for asset in matching[first : first + limit]
        ]
        return WindowResult(
            first=first,
            rows=rows,
            total_count=len(matching),
            collection_revision=42,
        )

    def find_row_by_path(self, query: AssetQuery, path: Path):
        self.row_lookup_calls.append(path)
        target = path.name if path.is_absolute() else path.as_posix()
        for index, asset in enumerate(self._matching_assets(query)):
            if asset.path.as_posix() == target or asset.path.name == target:
                return index
        return None

    def find_live_partner(self, _asset_id: str, _source_path: Path):
        return None


    def _matching_assets(self, query: AssetQuery):
        assets = list(self.assets)
        if query.album_path != RECENTLY_DELETED_DIR_NAME:
            assets = [
                asset
                for asset in assets
                if asset.parent_album_path != RECENTLY_DELETED_DIR_NAME
                and not asset.path.as_posix().startswith(
                    f"{RECENTLY_DELETED_DIR_NAME}/"
                )
            ]
        if query.asset_ids:
            wanted = set(query.asset_ids)
            assets = [asset for asset in assets if asset.id in wanted]
        if query.album_path:
            prefix = query.album_path.rstrip("/") + "/"
            assets = [
                asset
                for asset in assets
                if asset.parent_album_path == query.album_path
                or (
                    query.include_subalbums
                    and isinstance(asset.parent_album_path, str)
                    and asset.parent_album_path.startswith(prefix)
                )
            ]
        if query.media_types:
            allowed = {media_type.value for media_type in query.media_types}
            assets = [asset for asset in assets if asset.media_type.value in allowed]
        if query.is_favorite is not None:
            assets = [
                asset for asset in assets if asset.is_favorite is query.is_favorite
            ]
        return assets

    def _row_for_asset(self, asset: Asset, root: Path):
        rel = asset.path.as_posix()
        album_path = self._album_path_for(root)
        view_rel = rel
        if album_path:
            prefix = album_path.rstrip("/") + "/"
            if rel.startswith(prefix):
                view_rel = rel[len(prefix):]
        return {
            "id": asset.id,
            "rel": view_rel,
            "media_type": 1 if asset.media_type == MediaType.VIDEO else 0,
            "bytes": asset.size_bytes,
            "dt": asset.created_at.isoformat() if asset.created_at else None,
            "w": asset.width,
            "h": asset.height,
            "dur": asset.duration,
            "is_favorite": asset.is_favorite,
            "parent_album_path": asset.parent_album_path,
        }

    def _album_path_for(self, root: Path) -> str | None:
        try:
            rel = root.resolve().relative_to(self.library_root.resolve())
        except (OSError, ValueError):
            try:
                rel = root.relative_to(self.library_root)
            except ValueError:
                return None
        rel_str = rel.as_posix()
        return None if rel_str in ("", ".") else rel_str


class _FailingOnceQueryService(_FakeQueryService):
    def __init__(self, assets, *, fail_offset: int):
        super().__init__(assets)
        self.fail_offset = fail_offset
        self.failed = False

    def read_query_asset_rows(self, root: Path, query: AssetQuery):
        if query.offset >= self.fail_offset and not self.failed:
            self.failed = True
            raise RuntimeError("transient deep window failure")
        return super().read_query_asset_rows(root, query)

    def read_query_asset_window(
        self,
        root: Path,
        query: AssetQuery,
        first: int,
        limit: int,
    ):
        if first >= self.fail_offset and not self.failed:
            self.failed = True
            raise RuntimeError("transient deep window failure")
        return super().read_query_asset_window(root, query, first, limit)


def _jpeg_bytes() -> bytes:
    data = BytesIO()
    Image.new("RGB", (4, 4), (0x33, 0x66, 0x99)).save(data, format="JPEG")
    return data.getvalue()


def test_scan_row_to_dto_decodes_micro_thumbnail_bytes() -> None:
    dto = scan_row_to_dto(
        Path("/library"),
        "photo.jpg",
        {
            "id": "asset",
            "rel": "photo.jpg",
            "media_type": 0,
            "micro_thumbnail": _jpeg_bytes(),
        },
    )

    assert dto is not None
    assert isinstance(dto.micro_thumbnail, QImage)
    assert not dto.micro_thumbnail.isNull()
    assert "micro_thumbnail" not in dto.metadata


def test_scan_row_to_dto_ignores_invalid_micro_thumbnail_bytes() -> None:
    dto = scan_row_to_dto(
        Path("/library"),
        "photo.jpg",
        {
            "id": "asset",
            "rel": "photo.jpg",
            "media_type": 0,
            "micro_thumbnail": b"not-an-image",
        },
    )

    assert dto is not None
    assert dto.micro_thumbnail is None


def test_diagnostic_snapshot_contains_only_in_memory_collection_state() -> None:
    store = GalleryCollectionStore(
        _FakeQueryService([]),
        library_root=Path("/private/photos"),
    )
    store._total_count = 25
    store._collection_revision = 9
    store._pending_scan_rels.update({"secret/a.jpg", "secret/b.jpg"})

    snapshot = store.diagnostic_snapshot()

    assert snapshot["row_count"] == 25
    assert snapshot["collection_revision"] == 9
    assert snapshot["pending_scan_rows"] == 2
    assert "private" not in str(snapshot)
    assert "secret" not in str(snapshot)


def test_load_initial_window_uses_sparse_cache() -> None:
    assets = [
        Asset(
            id=str(i),
            album_id="a",
            path=Path(f"asset_{i}.jpg"),
            media_type=MediaType.IMAGE,
            size_bytes=1,
        )
        for i in range(600)
    ]
    store = GalleryCollectionStore(_FakeQueryService(assets), library_root=Path("."))
    store._path_cache.exists_cached = lambda path: True  # type: ignore[method-assign]

    store.load_selection(Path("."), query=AssetQuery())

    assert store.count() == 600
    assert 0 < len(store._row_cache) <= store.MAX_WINDOW_SIZE
    assert min(store._row_cache) == 0


def test_gallery_window_fetch_uses_window_api_without_extra_count() -> None:
    assets = [
        Asset(
            id=str(i),
            album_id="a",
            path=Path(f"asset_{i}.jpg"),
            media_type=MediaType.IMAGE,
            size_bytes=1,
        )
        for i in range(600)
    ]
    service = _FakeQueryService(assets)
    store = GalleryCollectionStore(service, library_root=Path("."))
    store._path_cache.exists_cached = lambda path: True  # type: ignore[method-assign]

    store.load_selection(Path("."), query=AssetQuery())

    assert service.read_calls == [(0, 320)]
    assert service.count_calls == 0


def test_gallery_applies_scan_batch_without_full_reset() -> None:
    assets = [
        Asset(
            id=str(i),
            album_id="a",
            path=Path(f"asset_{i}.jpg"),
            media_type=MediaType.IMAGE,
            size_bytes=1,
        )
        for i in range(120)
    ]
    service = _FakeQueryService(assets)
    store = GalleryCollectionStore(service, library_root=Path("."))
    store._path_cache.exists_cached = lambda path: True  # type: ignore[method-assign]
    store.load_selection(Path("."), query=AssetQuery())
    refreshes: list[object] = []
    store.data_changed.connect(lambda: refreshes.append("changed"))

    store.handle_scan_batch(
        SimpleNamespace(
            root=Path("."),
            collection_revision=99,
            rows=[
                {
                    "rel": "asset_0.jpg",
                    "id": "0",
                    "dt": datetime(2024, 1, 1).isoformat(),
                    "thumbnail_state": "ready",
                    "micro_thumbnail": b"thumb",
                }
            ],
        )
    )

    assert store.snapshot_signature()[2] >= 99
    assert store.count() == 120


class _BackfillQueryService(_FakeQueryService):
    def __init__(self, *, library_root: Path) -> None:
        super().__init__([], library_root=library_root)
        self.backfill_requests: list[tuple[int, int]] = []

    def request_thumbnail_backfill(
        self,
        root: Path,
        query: AssetQuery,
        first: int,
        limit: int,
    ) -> int:
        del root, query
        self.backfill_requests.append((first, limit))
        if self.assets:
            return 0
        return 1

    def complete_backfill(self) -> None:
        self.assets.append(
            Asset(
                id="backfilled",
                album_id="a",
                path=Path("backfilled.jpg"),
                media_type=MediaType.IMAGE,
                size_bytes=1,
            )
        )


class _VisibleBackfillQueryService(_BackfillQueryService):
    def request_thumbnail_backfill(
        self,
        root: Path,
        query: AssetQuery,
        first: int,
        limit: int,
    ) -> int:
        del root, query
        self.backfill_requests.append((first, limit))
        return 1


def test_gallery_requests_visible_window_stale_backfill_once() -> None:
    service = _BackfillQueryService(library_root=Path("."))
    store = GalleryCollectionStore(service, library_root=Path("."))
    store._path_cache.exists_cached = lambda path: True  # type: ignore[method-assign]

    store.load_selection(Path("."), query=AssetQuery())
    store.prioritize_rows(0, 20)

    assert store.count() == 0
    assert service.backfill_requests == [(0, store.INITIAL_VISIBLE_ROWS * store.WINDOW_MULTIPLIER)]
    service.complete_backfill()
    assert store.flush_pending_thumbnail_backfill() is False
    assert store.count() == 1
    assert store.snapshot_signature()[2] >= 42


def test_gallery_shows_stale_rows_while_scheduling_thumbnail_backfill() -> None:
    service = _VisibleBackfillQueryService(library_root=Path("."))
    service.assets.append(
        Asset(
            id="stale",
            album_id="a",
            path=Path("stale.jpg"),
            media_type=MediaType.IMAGE,
            size_bytes=1,
        )
    )
    store = GalleryCollectionStore(service, library_root=Path("."))
    store._path_cache.exists_cached = lambda path: True  # type: ignore[method-assign]

    store.load_selection(Path("."), query=AssetQuery())

    assert store.count() == 1
    assert store.asset_at(0) is not None
    assert service.backfill_requests == [(0, store.MIN_WINDOW_SIZE)]


def test_scan_batch_can_be_recorded_without_immediate_refresh(tmp_path: Path) -> None:
    asset = Asset(
        id="existing",
        album_id="a",
        path=Path("existing.jpg"),
        media_type=MediaType.IMAGE,
        size_bytes=1,
        created_at=datetime(2024, 1, 1),
    )
    service = _FakeQueryService([asset], library_root=tmp_path)
    store = GalleryCollectionStore(service, library_root=tmp_path)
    store._path_cache.exists_cached = lambda path: True  # type: ignore[method-assign]
    store.load_selection(tmp_path, query=AssetQuery())
    calls = []
    original_reload = store._reload_window_for_visible_range

    def _recording_reload(*args, **kwargs):
        calls.append((args, kwargs))
        return original_reload(*args, **kwargs)

    store._reload_window_for_visible_range = _recording_reload  # type: ignore[method-assign]
    batch = SimpleNamespace(
        root=tmp_path,
        collection_revision=100,
        rows=[
            {
                "rel": "new.jpg",
                "id": "new",
                "dt": "2024-01-02T00:00:00",
                "media_type": 0,
                "bytes": 1,
                "thumbnail_state": "ready",
                "micro_thumbnail": b"micro",
            }
        ],
    )

    assert store.record_scan_batch(batch) is True
    assert calls == []

    store.flush_pending_scan_refresh()

    assert len(calls) == 1
    assert store.snapshot_signature()[2] >= 100


def test_thumbnail_backfill_completion_releases_requested_window(tmp_path: Path) -> None:
    asset = Asset(
        id="existing",
        album_id="a",
        path=Path("existing.jpg"),
        media_type=MediaType.IMAGE,
        size_bytes=1,
    )
    service = _FakeQueryService([asset], library_root=tmp_path)
    store = GalleryCollectionStore(service, library_root=tmp_path)
    store._path_cache.exists_cached = lambda path: True  # type: ignore[method-assign]
    store.load_selection(tmp_path, query=AssetQuery())
    store._thumbnail_backfill_windows = {(0, store.MIN_WINDOW_SIZE)}
    store._thumbnail_backfill_pending = True
    store._pending_scan_refresh = True
    batch = SimpleNamespace(
        job_id=f"thumbnail-backfill:{tmp_path}:0:{store.MIN_WINDOW_SIZE}",
        root=tmp_path,
        collection_revision=0,
        ready_count=0,
        rows=[],
    )

    assert not store.finish_thumbnail_backfill(tmp_path / "old-album")
    assert not store.record_scan_batch(SimpleNamespace(**{**vars(batch), "root": tmp_path / "old-album"}))
    assert store._thumbnail_backfill_pending

    assert store.record_scan_batch(batch) is False
    assert store._thumbnail_backfill_windows == set()
    assert store._thumbnail_backfill_pending is False
    assert store._pending_scan_refresh is False

    store._thumbnail_backfill_windows = {(0, store.MIN_WINDOW_SIZE)}
    store._thumbnail_backfill_pending = True
    assert store.finish_thumbnail_backfill(tmp_path)
    assert not store._thumbnail_backfill_windows
    assert not store._thumbnail_backfill_pending


def test_prioritize_rows_replaces_old_window_with_new_window() -> None:
    assets = [
        Asset(
            id=str(i),
            album_id="a",
            path=Path(f"asset_{i}.jpg"),
            media_type=MediaType.IMAGE,
            size_bytes=1,
        )
        for i in range(1200)
    ]
    store = GalleryCollectionStore(_FakeQueryService(assets), library_root=Path("."))
    store._path_cache.exists_cached = lambda path: True  # type: ignore[method-assign]
    store.load_selection(Path("."), query=AssetQuery())

    initial_keys = set(store._row_cache)
    store.prioritize_rows(900, 940)
    updated_keys = set(store._row_cache)

    assert store.count() == 1200
    assert 900 in updated_keys
    assert len(updated_keys) <= store.MAX_WINDOW_SIZE + 1
    assert initial_keys != updated_keys


def test_asset_at_does_not_fetch_row_outside_initial_window_synchronously() -> None:
    assets = [
        Asset(
            id=str(i),
            album_id="a",
            path=Path(f"asset_{i}.jpg"),
            media_type=MediaType.IMAGE,
            size_bytes=1,
        )
        for i in range(600)
    ]
    service = _FakeQueryService(assets)
    store = GalleryCollectionStore(service, library_root=Path("."))
    store._path_cache.exists_cached = lambda path: True  # type: ignore[method-assign]

    store.load_selection(Path("."), query=AssetQuery())

    assert store._window_range == (0, 319)
    assert 360 not in store._row_cache
    dto = store.asset_at(360)

    assert dto is None
    assert 360 not in store._row_cache
    assert service.read_calls == [(0, 320)]


def test_async_store_initial_load_never_queries_on_owner_thread() -> None:
    service = _FakeQueryService([])
    requests = []
    store = GalleryCollectionStore(service, library_root=Path("."))
    store.set_window_request_handler(requests.append)

    store.load_selection(Path("."), query=AssetQuery())

    assert service.read_calls == []
    assert len(requests) == 1
    assert store.count() == 0


def test_async_viewport_demand_schedules_visible_chunk_before_2000_item_warm_range() -> None:
    service = _FakeQueryService([])
    requests: list[GalleryWindowRequest] = []
    store = GalleryCollectionStore(service, library_root=Path("."))
    store.set_window_request_handler(requests.append)
    store.load_selection(Path("."), query=AssetQuery())
    store._total_count = 10_000
    requests.clear()
    demand = build_viewport_demand(
        generation=5,
        row_count=10_000,
        visible_first=5_000,
        visible_last=5_039,
        direction=1,
        screens_per_second=12.0,
        actively_scrolling=True,
    )

    store.reconcile_viewport_demand(demand)

    assert requests
    assert requests[0].priority == 0
    assert requests[0].view_first <= demand.visible_first <= requests[0].view_first + requests[0].limit
    assert all(request.limit <= MICRO_QUERY_CHUNK for request in requests)
    assert sum(request.limit for request in requests) <= MICRO_WARM_LIMIT
    assert all(request.view_first % MICRO_QUERY_CHUNK == 0 for request in requests[1:])
    assert {request.priority for request in requests} >= {0, 2}


def test_slow_viewport_prioritizes_exact_guard_before_aligned_warm_blocks() -> None:
    service = _FakeQueryService([])
    requests: list[GalleryWindowRequest] = []
    store = GalleryCollectionStore(service, library_root=Path("."))
    store.set_window_request_handler(requests.append)
    store.load_selection(Path("."), query=AssetQuery())
    store._total_count = 10_000
    requests.clear()
    demand = build_viewport_demand(
        generation=6,
        row_count=10_000,
        visible_first=5_000,
        visible_last=5_039,
        direction=1,
        screens_per_second=9.0,
        actively_scrolling=True,
        intent="slow_continuous",
    )

    store.reconcile_viewport_demand(demand)

    assert requests
    assert requests[0].priority == 0
    assert requests[0].view_first == demand.full_guard_first
    assert requests[0].view_first + requests[0].limit - 1 == demand.full_guard_last
    assert any(request.priority == 1 for request in requests)
    assert all(request.limit <= MICRO_QUERY_CHUNK for request in requests[1:])


def test_async_window_results_merge_into_sparse_cache() -> None:
    service = _FakeQueryService([])
    requests: list[GalleryWindowRequest] = []
    store = GalleryCollectionStore(service, library_root=Path("."))
    store.set_window_request_handler(requests.append)
    store.load_selection(Path("."), query=AssetQuery())
    store._total_count = 10_000
    requests.clear()
    demand = build_viewport_demand(
        generation=6,
        row_count=10_000,
        visible_first=5_000,
        visible_last=5_019,
        direction=1,
        screens_per_second=12.0,
        actively_scrolling=True,
    )
    store.reconcile_viewport_demand(demand)
    visible_request = next(request for request in requests if request.priority == 0)
    warm_request = next(request for request in requests if request.priority == 2)
    visible_dto = scan_row_to_dto(
        Path("."),
        "visible.jpg",
        {"id": "visible", "rel": "visible.jpg", "media_type": 0},
    )
    warm_dto = scan_row_to_dto(
        Path("."),
        "warm.jpg",
        {"id": "warm", "rel": "warm.jpg", "media_type": 0},
    )
    assert visible_dto is not None and warm_dto is not None

    assert store.apply_window_result(
        GalleryWindowResult(
            generation=visible_request.generation,
            first=visible_request.view_first,
            last=visible_request.view_first,
            rows={visible_request.view_first: visible_dto},
            total_count=10_000,
            collection_revision=0,
            demand_generation=demand.generation,
            priority=0,
        )
    )
    assert store.apply_window_result(
        GalleryWindowResult(
            generation=warm_request.generation,
            first=warm_request.view_first,
            last=warm_request.view_first,
            rows={warm_request.view_first: warm_dto},
            total_count=10_000,
            collection_revision=0,
            demand_generation=demand.generation,
            priority=2,
        )
    )

    assert store.asset_at(visible_request.view_first) is visible_dto
    assert store.asset_at(warm_request.view_first) is warm_dto
    assert len(store._row_cache) <= MICRO_WARM_LIMIT


def test_micro_row_cache_trim_is_bounded_and_preserves_warm_rows() -> None:
    store = GalleryCollectionStore(_FakeQueryService([]), library_root=Path("."))
    store._total_count = MICRO_WARM_LIMIT + 100
    store._warm_range = (MICRO_WARM_LIMIT - 100, MICRO_WARM_LIMIT + 99)
    dto = scan_row_to_dto(
        Path("."),
        "asset.jpg",
        {"id": "asset", "rel": "asset.jpg", "media_type": 0},
    )
    assert dto is not None
    for row in range(MICRO_WARM_LIMIT + 64):
        store._row_cache[row] = dto

    needs_more = store.trim_row_cache_step(max_items=32, budget_ms=100.0)

    assert needs_more is True
    assert len(store._row_cache) == MICRO_WARM_LIMIT + 32
    assert all(row in store._row_cache for row in range(MICRO_WARM_LIMIT, MICRO_WARM_LIMIT + 64))

    while store.trim_row_cache_step(max_items=32, budget_ms=100.0):
        pass
    assert len(store._row_cache) == MICRO_WARM_LIMIT


def test_async_window_results_from_same_revision_batch_all_merge() -> None:
    service = _FakeQueryService([])
    requests: list[GalleryWindowRequest] = []
    store = GalleryCollectionStore(service, library_root=Path("."))
    store.set_window_request_handler(requests.append)
    store.load_selection(Path("."), query=AssetQuery())
    store._total_count = 10_000
    requests.clear()
    demand = build_viewport_demand(
        generation=7,
        row_count=10_000,
        visible_first=5_000,
        visible_last=5_019,
        direction=1,
        screens_per_second=12.0,
        actively_scrolling=True,
    )
    store.reconcile_viewport_demand(demand)
    first_request, second_request = requests[:2]
    first_dto = scan_row_to_dto(
        Path("."),
        "first.jpg",
        {"id": "first", "rel": "first.jpg", "media_type": 0},
    )
    second_dto = scan_row_to_dto(
        Path("."),
        "second.jpg",
        {"id": "second", "rel": "second.jpg", "media_type": 0},
    )
    assert first_dto is not None and second_dto is not None

    for request, dto in ((first_request, first_dto), (second_request, second_dto)):
        assert store.apply_window_result(
            GalleryWindowResult(
                generation=request.generation,
                first=request.view_first,
                last=request.view_first,
                rows={request.view_first: dto},
                total_count=10_000,
                collection_revision=42,
                requested_revision=request.collection_revision,
                demand_generation=demand.generation,
            )
        )

    assert store.asset_at(first_request.view_first) is first_dto
    assert store.asset_at(second_request.view_first) is second_dto


def test_async_window_result_older_than_current_collection_revision_is_rejected() -> None:
    service = _FakeQueryService([])
    requests: list[GalleryWindowRequest] = []
    store = GalleryCollectionStore(service, library_root=Path("."))
    store.set_window_request_handler(requests.append)
    store.load_selection(Path("."), query=AssetQuery())
    request = requests[-1]
    dto = scan_row_to_dto(
        Path("."),
        "stale.jpg",
        {"id": "stale", "rel": "stale.jpg", "media_type": 0},
    )
    assert dto is not None
    store._collection_revision = request.collection_revision + 1

    assert store.apply_window_result(
        GalleryWindowResult(
            generation=request.generation,
            first=0,
            last=0,
            rows={0: dto},
            total_count=1,
            collection_revision=request.collection_revision,
            requested_revision=request.collection_revision,
        )
    ) is False
    assert store.asset_at(0) is None


def test_old_active_window_result_is_reused_only_inside_current_warm_range() -> None:
    service = _FakeQueryService([])
    requests: list[GalleryWindowRequest] = []
    store = GalleryCollectionStore(service, library_root=Path("."))
    store.set_window_request_handler(requests.append)
    store.load_selection(Path("."), query=AssetQuery())
    initial_request = requests[-1]
    store._total_count = 10_000
    old_demand = build_viewport_demand(
        generation=8,
        row_count=10_000,
        visible_first=5_000,
        visible_last=5_019,
        direction=1,
        screens_per_second=12.0,
        actively_scrolling=True,
    )
    store.reconcile_viewport_demand(old_demand)
    relevant_request = next(
        request
        for request in requests
        if request.priority == 0 and request.demand_generation == old_demand.generation
    )
    current_demand = build_viewport_demand(
        generation=9,
        row_count=10_000,
        visible_first=5_100,
        visible_last=5_119,
        direction=1,
        screens_per_second=12.0,
        actively_scrolling=True,
    )
    store.reconcile_viewport_demand(current_demand)
    irrelevant = scan_row_to_dto(
        Path("."),
        "irrelevant.jpg",
        {"id": "irrelevant", "rel": "irrelevant.jpg", "media_type": 0},
    )
    assert irrelevant is not None

    assert store.apply_window_result(
        GalleryWindowResult(
            generation=initial_request.generation,
            first=0,
            last=0,
            rows={0: irrelevant},
            total_count=10_000,
            collection_revision=0,
            demand_generation=0,
        )
    ) is False
    assert store.asset_at(0) is None

    relevant = scan_row_to_dto(
        Path("."),
        "relevant.jpg",
        {"id": "relevant", "rel": "relevant.jpg", "media_type": 0},
    )
    assert relevant is not None
    assert current_demand.warm_first <= relevant_request.view_first <= current_demand.warm_last
    assert store.apply_window_result(
        GalleryWindowResult(
            generation=relevant_request.generation,
            first=relevant_request.view_first,
            last=relevant_request.view_first,
            rows={relevant_request.view_first: relevant},
            total_count=10_000,
            collection_revision=0,
            demand_generation=old_demand.generation,
        )
    ) is True
    assert store.asset_at(relevant_request.view_first) is relevant


def test_window_loader_keeps_explicit_row_request_when_viewport_generation_changes(
    qapp,
) -> None:
    del qapp
    loader = GalleryWindowLoader()
    loader._active_generation = 999
    dropped: list[int] = []
    loader.requestsDropped.connect(lambda generations: dropped.extend(generations))

    def request(
        generation: int,
        *,
        demand_generation: int,
    ) -> GalleryWindowRequest:
        return GalleryWindowRequest(
            generation=generation,
            root=Path("."),
            query=AssetQuery(),
            query_service=object(),
            view_first=generation * 10,
            raw_first=generation * 10,
            limit=10,
            demand_generation=demand_generation,
        )

    loader.request(request(1, demand_generation=1))
    loader.request(request(2, demand_generation=0))
    loader.request(request(3, demand_generation=2))

    assert dropped == [1]
    assert [item.generation for item in loader._queued_requests] == [2, 3]
    loader.shutdown()


def test_window_loader_generation_is_isolated_per_surface(qapp) -> None:
    del qapp
    loader = GalleryWindowLoader()
    loader._active_generation = 999
    service = object()

    def request(generation: int, surface_id: str, demand_generation: int) -> GalleryWindowRequest:
        return GalleryWindowRequest(
            generation=generation,
            root=Path("."),
            query=AssetQuery(),
            query_service=service,
            view_first=generation * 100,
            raw_first=generation * 100,
            limit=10,
            demand_generation=demand_generation,
            surface_id=surface_id,
        )

    loader.request(request(1, "gallery", 1))
    loader.request(request(2, "filmstrip", 1))
    loader.request(request(3, "gallery", 2))

    assert [(item.surface_id, item.generation) for item in loader._queued_requests] == [
        ("filmstrip", 2),
        ("gallery", 3),
    ]
    loader.shutdown()


def test_window_loader_discards_only_released_surface_viewport_work(qapp) -> None:
    del qapp
    loader = GalleryWindowLoader()
    loader._active_generation = 999
    service = object()
    dropped = []
    loader.requestsDropped.connect(lambda generations: dropped.extend(generations))

    def request(generation: int, surface_id: str, demand_generation: int) -> GalleryWindowRequest:
        return GalleryWindowRequest(
            generation=generation,
            root=Path("."),
            query=AssetQuery(),
            query_service=service,
            view_first=generation * 100,
            raw_first=generation * 100,
            limit=10,
            demand_generation=demand_generation,
            surface_id=surface_id,
        )

    loader.request(request(1, "gallery", 1))
    loader.request(request(2, "filmstrip", 1))
    loader.request(request(3, "filmstrip", 0))
    loader.discard_queued("filmstrip")

    assert [(item.surface_id, item.generation) for item in loader._queued_requests] == [
        ("gallery", 1),
        ("filmstrip", 3),
    ]
    assert dropped == [2]
    loader.shutdown()


def test_store_keeps_disjoint_surface_rows_relevant_and_reports_ranges() -> None:
    store = GalleryCollectionStore(None, library_root=Path("/library"))
    store._total_count = 2_000
    gallery = build_viewport_demand(
        surface_id="gallery",
        generation=1,
        row_count=2_000,
        visible_first=10,
        visible_last=19,
        direction=0,
        screens_per_second=0.0,
        actively_scrolling=False,
    )
    filmstrip = build_viewport_demand(
        surface_id="filmstrip",
        generation=1,
        row_count=2_000,
        visible_first=1_000,
        visible_last=1_005,
        direction=0,
        screens_per_second=0.0,
        actively_scrolling=False,
    )
    store.reconcile_viewport_demand(gallery)
    store.reconcile_viewport_demand(filmstrip)
    first = scan_row_to_dto(
        Path("/library"), "10.jpg", {"id": "10", "rel": "10.jpg", "media_type": 0}
    )
    second = scan_row_to_dto(
        Path("/library"),
        "1000.jpg",
        {"id": "1000", "rel": "1000.jpg", "media_type": 0},
    )
    assert first is not None and second is not None
    store._row_cache[10] = first
    store._row_cache[1_000] = second

    assert store._row_is_currently_relevant(10)
    assert store._row_is_currently_relevant(1_000)
    assert store.snapshot_signature()[1] == ((10, 10), (1_000, 1_000))

    store.release_viewport_demand("filmstrip")
    assert store._row_is_currently_relevant(10)
    assert not store._row_is_currently_relevant(1_000)


def test_released_surface_rejects_inflight_viewport_result() -> None:
    store = GalleryCollectionStore(None, library_root=Path("/library"))
    store._total_count = 2_000
    demand = build_viewport_demand(
        surface_id="filmstrip",
        generation=7,
        row_count=2_000,
        visible_first=1_000,
        visible_last=1_005,
        direction=0,
        screens_per_second=0.0,
        actively_scrolling=False,
    )
    store.reconcile_viewport_demand(demand)
    dto = scan_row_to_dto(
        Path("/library"),
        "1000.jpg",
        {"id": "1000", "rel": "1000.jpg", "media_type": 0},
    )
    assert dto is not None
    store._pending_window_generations.add(42)
    store.release_viewport_demand("filmstrip")

    applied = store.apply_window_result(
        GalleryWindowResult(
            generation=42,
            first=1_000,
            last=1_000,
            rows={1_000: dto},
            total_count=2_000,
            collection_revision=0,
            demand_generation=demand.generation,
            surface_id="filmstrip",
        )
    )

    assert applied is False
    assert store.asset_at(1_000) is None


def test_window_loader_drops_duplicate_of_active_query_window(qapp) -> None:
    del qapp
    loader = GalleryWindowLoader()
    active = GalleryWindowRequest(
        generation=1,
        root=Path("."),
        query=AssetQuery(),
        query_service=object(),
        view_first=100,
        raw_first=100,
        limit=256,
        demand_generation=1,
        priority=2,
    )
    duplicate = GalleryWindowRequest(
        generation=2,
        root=active.root,
        query=active.query,
        query_service=active.query_service,
        view_first=active.view_first,
        raw_first=active.raw_first,
        limit=active.limit,
        collection_revision=active.collection_revision,
        demand_generation=2,
        priority=0,
    )
    loader._active_generation = active.generation
    loader._active_request = active
    dropped: list[int] = []
    loader.requestsDropped.connect(lambda generations: dropped.extend(generations))

    loader.request(duplicate)

    assert dropped == [duplicate.generation]
    assert loader._queued_requests == []
    loader.shutdown()


def test_async_store_applies_only_current_generation_and_revision() -> None:
    service = _FakeQueryService([])
    requests = []
    store = GalleryCollectionStore(service, library_root=Path("."))
    store.set_window_request_handler(requests.append)
    store.load_selection(Path("."), query=AssetQuery())
    request = requests[-1]
    dto = scan_row_to_dto(
        Path("."),
        "photo.jpg",
        {"id": "photo", "rel": "photo.jpg", "media_type": 0},
    )
    assert dto is not None

    stale = GalleryWindowResult(
        generation=request.generation - 1,
        first=0,
        last=0,
        rows={0: dto},
        total_count=1,
        collection_revision=request.collection_revision,
        requested_revision=request.collection_revision,
    )
    assert store.apply_window_result(stale) is False
    assert store.count() == 0

    current = GalleryWindowResult(
        generation=request.generation,
        first=0,
        last=0,
        rows={0: dto},
        total_count=1,
        collection_revision=request.collection_revision,
        requested_revision=request.collection_revision,
    )
    assert store.apply_window_result(current) is True
    assert store.asset_at(0) is dto


def test_async_ensure_row_loaded_only_schedules_window() -> None:
    service = _FakeQueryService([])
    requests = []
    store = GalleryCollectionStore(service, library_root=Path("."))
    store.set_window_request_handler(requests.append)
    store.load_selection(Path("."), query=AssetQuery())
    store._total_count = 1_000
    requests.clear()

    assert store.ensure_row_loaded(700) is False
    assert service.read_calls == []
    assert len(requests) == 1
    assert requests[0].demand_generation == 0


def test_async_ensure_row_loaded_emits_when_requested_row_arrives() -> None:
    service = _FakeQueryService([])
    requests = []
    store = GalleryCollectionStore(service, library_root=Path("."))
    store.set_window_request_handler(requests.append)
    store.load_selection(Path("."), query=AssetQuery())
    store._total_count = 1_000
    requests.clear()
    loaded = []
    store.row_loaded.connect(loaded.append)

    assert store.ensure_row_loaded(700) is False
    request = requests[-1]
    dto = scan_row_to_dto(
        Path("."),
        "deep.jpg",
        {"id": "deep", "rel": "deep.jpg", "media_type": 0},
    )
    assert dto is not None

    assert store.apply_window_result(
        GalleryWindowResult(
            generation=request.generation,
            first=request.view_first,
            last=700,
            rows={700: dto},
            total_count=1_000,
            collection_revision=request.collection_revision,
            requested_revision=request.collection_revision,
        )
    )
    assert loaded == [700]


def test_async_window_preserves_optimistic_move_destination(tmp_path: Path, qapp) -> None:
    del qapp
    root = tmp_path / "Library"
    source_root = root / "Album"
    target_root = root / "Target"
    source_root.mkdir(parents=True)
    target_root.mkdir()
    assets = [
        Asset(
            id="moving",
            album_id="a",
            path=Path("Album/moving.jpg"),
            parent_album_path="Album",
            media_type=MediaType.IMAGE,
            size_bytes=1,
        ),
        Asset(
            id="existing",
            album_id="b",
            path=Path("Album/existing.jpg"),
            parent_album_path="Album",
            media_type=MediaType.IMAGE,
            size_bytes=1,
        ),
    ]
    service = _FakeQueryService(assets, library_root=root)
    store = GalleryCollectionStore(service, library_root=root)
    store._path_cache.exists_cached = lambda path: True  # type: ignore[method-assign]
    store.load_selection(root, query=AssetQuery())

    removed_rows, inserted = store.apply_optimistic_move(
        [source_root / "moving.jpg"],
        target_root,
        is_delete=False,
    )
    store.remove_rows(removed_rows, emit=False)
    store.append_dtos(inserted)

    requests: list[GalleryWindowRequest] = []
    store.set_window_request_handler(requests.append)
    store.prioritize_rows(0, 1)

    request = requests[-1]
    assert [dto.abs_path for dto in request.pending_insertions] == [
        target_root / "moving.jpg"
    ]

    results = []
    signals = _GalleryWindowSignals()
    signals.completed.connect(results.append)
    _GalleryWindowWorker(request, signals).run()

    assert results[0].total_count == 2
    assert [dto.abs_path for dto in results[0].rows.values()] == [
        root / "Album" / "existing.jpg",
        target_root / "moving.jpg",
    ]


def test_async_window_fetches_replacement_rows_for_pending_sources(qapp) -> None:
    del qapp

    class _WindowService:
        def __init__(self) -> None:
            self.calls: list[tuple[int, int]] = []

        def read_gallery_asset_window(
            self,
            root: Path,
            query: AssetQuery,
            first: int,
            limit: int,
        ) -> WindowResult:
            del root, query
            self.calls.append((first, limit))
            return WindowResult(
                first=first,
                rows=[
                    {"id": str(index), "rel": f"{index}.jpg", "media_type": 0}
                    for index in range(4)
                ],
                total_count=4,
                collection_revision=1,
            )

    service = _WindowService()
    request = GalleryWindowRequest(
        generation=1,
        root=Path("/library"),
        query=AssetQuery(),
        query_service=service,
        view_first=0,
        raw_first=0,
        limit=3,
        pending_source_ids=frozenset({"1"}),
        pending_source_count=1,
        request_backfill=False,
    )
    results = []
    signals = _GalleryWindowSignals()
    signals.completed.connect(results.append)

    _GalleryWindowWorker(request, signals).run()

    assert service.calls == [(0, 4)]
    assert results[0].last == 2
    assert results[0].total_count == 3
    assert [dto.id for dto in results[0].rows.values()] == ["0", "2", "3"]


def test_window_loader_resolves_blocked_anchor_off_gui_thread(tmp_path: Path, qapp) -> None:
    current = tmp_path / "current.jpg"
    entered = threading.Event()
    release = threading.Event()
    worker_threads: list[int] = []

    class _BlockingAnchorService:
        def read_gallery_asset_window(
            self,
            root: Path,
            query: AssetQuery,
            first: int,
            limit: int,
        ) -> WindowResult:
            del root, query, limit
            rel = "current.jpg" if first == 700 else "visible.jpg"
            asset_id = "current" if first == 700 else "visible"
            return WindowResult(
                first=first,
                rows=[{"id": asset_id, "rel": rel, "media_type": 0}],
                total_count=1_000,
                collection_revision=9,
            )

        def find_row_by_path(self, query: AssetQuery, path: Path) -> int:
            del query
            assert path == current
            worker_threads.append(threading.get_ident())
            entered.set()
            assert release.wait(2.0)
            return 700

    loader = GalleryWindowLoader()
    results: list[GalleryWindowResult] = []
    loader.resultReady.connect(results.append)
    loader.request(
        GalleryWindowRequest(
            generation=1,
            root=tmp_path,
            query=AssetQuery(),
            query_service=_BlockingAnchorService(),
            view_first=0,
            raw_first=0,
            limit=1,
            request_backfill=False,
            selection_anchor=GallerySelectionAnchor(current, "current", 700),
        )
    )

    deadline = time.monotonic() + 2.0
    while not entered.is_set() and time.monotonic() < deadline:
        qapp.processEvents()
        time.sleep(0.005)
    assert entered.is_set()
    assert worker_threads == [worker_threads[0]]
    assert worker_threads[0] != threading.get_ident()

    heartbeat: list[bool] = []
    QTimer.singleShot(0, lambda: heartbeat.append(True))
    qapp.processEvents()
    assert heartbeat == [True]

    release.set()
    deadline = time.monotonic() + 2.0
    while not results and time.monotonic() < deadline:
        qapp.processEvents()
        time.sleep(0.005)
    loader.shutdown()

    assert results
    anchor_result = results[0].selection_anchor_result
    assert anchor_result is not None
    assert anchor_result.status == "resolved"
    assert anchor_result.row == 700
    assert anchor_result.dto is not None
    assert anchor_result.dto.abs_path == current


def test_scan_revisions_atomically_relocate_anchor_across_1000_assets() -> None:
    root = Path("/library")
    service = _FakeQueryService([], library_root=root)
    requests: list[GalleryWindowRequest] = []
    store = GalleryCollectionStore(service, library_root=root)
    store.set_window_request_handler(requests.append)
    store.load_selection(root, query=AssetQuery())
    current = scan_row_to_dto(
        root,
        "current.jpg",
        {"id": "current", "rel": "current.jpg", "media_type": 0},
    )
    first = scan_row_to_dto(
        root,
        "first.jpg",
        {"id": "first", "rel": "first.jpg", "media_type": 0},
    )
    assert current is not None and first is not None
    store._total_count = 500
    store._collection_revision = 10
    store._row_cache[0] = first
    store._row_cache[300] = current
    session = MediaSelectionSession()
    session.bind_collection(store)
    session.set_current_row(300)
    requests.clear()

    for revision, total_count, resolved_row in ((11, 500, 301), (12, 1_000, 302)):
        store._request_async_chunk(0, 79, demand_generation=0, priority=0)
        request = requests[-1]
        assert request.selection_anchor is not None
        assert store.apply_window_result(
            GalleryWindowResult(
                generation=request.generation,
                first=0,
                last=0,
                rows={0: first},
                total_count=total_count,
                collection_revision=revision,
                requested_revision=request.collection_revision,
                selection_anchor_result=GallerySelectionAnchorResult(
                    anchor=request.selection_anchor,
                    status="resolved",
                    row=resolved_row,
                    dto=current,
                    elapsed_ms=1.25,
                ),
            )
        )
        assert session.current_row() == resolved_row
        assert session.current_source() == current.abs_path
        assert store.cached_row_for_path(current.abs_path) == resolved_row
        assert store.selection_anchor_status(current.abs_path) == "resolved"

    assert service.row_lookup_calls == []


@pytest.mark.parametrize("refresh", ["reload", "same_selection", "changed_membership"])
def test_same_query_reload_preserves_deep_anchor_when_db_revision_is_unchanged(refresh) -> None:
    root = Path("/library")
    service = _FakeQueryService([], library_root=root)
    requests: list[GalleryWindowRequest] = []
    store = GalleryCollectionStore(service, library_root=root)
    store.set_window_request_handler(requests.append)
    store.load_selection(root, query=AssetQuery())
    initial_request = requests[-1]
    first = scan_row_to_dto(
        root,
        "first.jpg",
        {"id": "first", "rel": "first.jpg", "media_type": 0},
    )
    current = scan_row_to_dto(
        root,
        "current.jpg",
        {"id": "current", "rel": "current.jpg", "media_type": 0},
    )
    assert first is not None and current is not None
    assert store.apply_window_result(
        GalleryWindowResult(
            generation=initial_request.generation,
            first=0,
            last=79,
            rows={0: first, 700: current},
            total_count=1_000,
            collection_revision=42,
            requested_revision=initial_request.collection_revision,
        )
    )
    session = MediaSelectionSession()
    session.bind_collection(store)
    assert session.set_current_row(700) == current.abs_path
    selected_anchor = store._selection_anchor
    assert selected_anchor is not None
    requests.clear()

    if refresh == "reload":
        store.reload_current_selection()
    else:
        query = AssetQuery(asset_ids=["first", "current"]) if refresh == "changed_membership" else AssetQuery()
        store.load_selection(root, query=query, preserve_selection_anchor=True)

    assert len(requests) == 1
    reload_request = requests[0]
    assert reload_request.selection_anchor is not None
    assert reload_request.selection_anchor.path == current.abs_path
    assert reload_request.selection_anchor.previous_row == 700
    assert (
        reload_request.selection_anchor.selection_version
        > selected_anchor.selection_version
    )
    assert session.selection_state() is MediaSelectionState.ANCHOR_RESOLVING
    assert store.apply_window_result(
        GalleryWindowResult(
            generation=reload_request.generation,
            first=0,
            last=79,
            rows={0: first},
            total_count=1_000,
            # The database did not change; only the Store reset generation did.
            collection_revision=42,
            requested_revision=reload_request.collection_revision,
            selection_anchor_result=GallerySelectionAnchorResult(
                anchor=reload_request.selection_anchor,
                status="resolved",
                row=700,
                dto=current,
            ),
        )
    )
    assert session.current_row() == 700
    assert session.current_source() == current.abs_path
    assert store.selection_anchor_status(current.abs_path) == "resolved"


def test_query_service_rebind_preserves_anchor_only_within_same_library() -> None:
    root = Path("/library")
    first_service = _FakeQueryService([], library_root=root)
    second_service = _FakeQueryService([], library_root=root)
    store = GalleryCollectionStore(first_service, library_root=root)
    requests: list[GalleryWindowRequest] = []
    store.set_window_request_handler(requests.append)
    store.load_selection(root, query=AssetQuery())
    current = scan_row_to_dto(
        root,
        "current.jpg",
        {"id": "current", "rel": "current.jpg", "media_type": 0},
    )
    assert current is not None
    store._total_count = 1_000
    store._row_cache[700] = current
    store.pin_path(current.abs_path, asset_id=str(current.id), previous_row=700)
    previous_anchor = store._selection_anchor
    assert previous_anchor is not None

    store.rebind_asset_query_service(second_service, Path("/library/../library"))

    preserved_anchor = store._selection_anchor
    assert preserved_anchor is not None
    assert preserved_anchor.path == current.abs_path
    assert preserved_anchor.selection_version > previous_anchor.selection_version
    assert store.selection_anchor_status(current.abs_path) == "pending"
    requests.clear()
    store.reload_current_selection()
    assert requests[-1].selection_anchor == store._selection_anchor

    store.load_selection(root, query=AssetQuery(is_favorite=True))

    assert store._selection_anchor is None
    assert store.selection_anchor_status(current.abs_path) is None

    store._total_count = 1_000
    store._row_cache[700] = current
    store.pin_path(current.abs_path, asset_id=str(current.id), previous_row=700)
    store.rebind_asset_query_service(second_service, Path("/other-library"))

    assert store._selection_anchor is None
    assert store.selection_anchor_status(current.abs_path) is None


def test_anchor_retry_preserves_source_until_resolved_then_missing_falls_back() -> None:
    root = Path("/library")
    service = _FakeQueryService([], library_root=root)
    requests: list[GalleryWindowRequest] = []
    store = GalleryCollectionStore(service, library_root=root)
    store.set_window_request_handler(requests.append)
    store.load_selection(root, query=AssetQuery())
    current = scan_row_to_dto(
        root,
        "current.jpg",
        {"id": "current", "rel": "current.jpg", "media_type": 0},
    )
    fallback = scan_row_to_dto(
        root,
        "fallback.jpg",
        {"id": "fallback", "rel": "fallback.jpg", "media_type": 0},
    )
    assert current is not None and fallback is not None
    store._total_count = 30
    store._collection_revision = 20
    store._row_cache[10] = current
    session = MediaSelectionSession()
    session.bind_collection(store)
    session.set_current_row(10)
    requests.clear()
    retry_tickets: list[GallerySelectionAnchorRetryTicket | None] = []
    store.selection_anchor_retry_requested.connect(retry_tickets.append)

    store._request_async_chunk(0, 19, demand_generation=0, priority=0)
    retry_request = requests[-1]
    assert retry_request.selection_anchor is not None
    assert store.apply_window_result(
        GalleryWindowResult(
            generation=retry_request.generation,
            first=0,
            last=0,
            rows={0: fallback},
            total_count=30,
            collection_revision=21,
            requested_revision=retry_request.collection_revision,
            selection_anchor_result=GallerySelectionAnchorResult(
                anchor=retry_request.selection_anchor,
                status="retry",
                elapsed_ms=10_000.0,
            ),
        )
    )
    assert session.current_row() == -1
    assert session.current_source() == current.abs_path
    assert retry_tickets[-1] is not None
    retry_ticket = retry_tickets[-1]
    assert retry_ticket.attempt == 1
    assert retry_ticket.delay_ms == 100

    assert store.retry_selection_anchor(retry_ticket)
    resolved_request = requests[-1]
    assert resolved_request.selection_anchor is not None
    assert resolved_request.view_first == 10
    assert resolved_request.limit == 1
    assert resolved_request.request_backfill is False
    assert resolved_request.demand_generation == 0
    assert resolved_request.purpose == "selection_anchor_retry"
    assert resolved_request.selection_anchor_retry_attempt == 1
    assert store.apply_window_result(
        GalleryWindowResult(
            generation=resolved_request.generation,
            first=0,
            last=0,
            rows={0: fallback},
            total_count=30,
            collection_revision=21,
            requested_revision=resolved_request.collection_revision,
            selection_anchor_result=GallerySelectionAnchorResult(
                anchor=resolved_request.selection_anchor,
                status="resolved",
                row=11,
                dto=current,
            ),
            purpose=resolved_request.purpose,
            selection_anchor_retry_attempt=(
                resolved_request.selection_anchor_retry_attempt
            ),
        )
    )
    assert session.current_row() == 11
    assert session.current_source() == current.abs_path

    store._request_async_chunk(0, 19, demand_generation=0, priority=0)
    missing_request = requests[-1]
    assert missing_request.selection_anchor is not None
    assert store.apply_window_result(
        GalleryWindowResult(
            generation=missing_request.generation,
            first=11,
            last=11,
            rows={11: fallback},
            total_count=30,
            collection_revision=23,
            requested_revision=missing_request.collection_revision,
            selection_anchor_result=GallerySelectionAnchorResult(
                anchor=missing_request.selection_anchor,
                status="missing",
            ),
        )
    )
    assert session.current_row() == 11
    assert session.current_source() == fallback.abs_path


def test_anchor_retry_is_bounded_and_needs_no_new_scan_revision(
    monkeypatch,
) -> None:
    root = Path("/library")
    service = _FakeQueryService([], library_root=root)
    requests: list[GalleryWindowRequest] = []
    store = GalleryCollectionStore(service, library_root=root)
    store.set_window_request_handler(requests.append)
    store.load_selection(root, query=AssetQuery())
    current = scan_row_to_dto(
        root,
        "current.jpg",
        {"id": "current", "rel": "current.jpg", "media_type": 0},
    )
    assert current is not None
    store._total_count = 30
    store._collection_revision = 20
    store._row_cache[10] = current
    store.pin_path(current.abs_path, asset_id=str(current.id), previous_row=10)
    session = MediaSelectionSession()
    session.bind_collection(store)
    assert session.set_current_row(10) == current.abs_path
    requests.clear()

    tickets: list[GallerySelectionAnchorRetryTicket | None] = []
    events: list[tuple[str, dict]] = []
    store.selection_anchor_retry_requested.connect(tickets.append)
    monkeypatch.setattr(
        "iPhoto.gui.viewmodels.gallery_collection_store.emit_detail_event",
        lambda name, **payload: events.append((name, payload)),
    )

    store._request_async_chunk(0, 0, demand_generation=0, priority=0)
    initial = requests[-1]
    assert initial.selection_anchor is not None
    assert store.apply_window_result(
        GalleryWindowResult(
            generation=initial.generation,
            first=0,
            last=0,
            rows={},
            total_count=30,
            collection_revision=20,
            requested_revision=initial.collection_revision,
            selection_anchor_result=GallerySelectionAnchorResult(
                anchor=initial.selection_anchor,
                status="retry",
            ),
        )
    )

    for attempt, delay_ms in enumerate((100, 250, 500), start=1):
        ticket = tickets[-1]
        assert isinstance(ticket, GallerySelectionAnchorRetryTicket)
        assert (ticket.attempt, ticket.delay_ms) == (attempt, delay_ms)
        assert store.retry_selection_anchor(ticket)
        request = requests[-1]
        assert request.purpose == "selection_anchor_retry"
        assert request.selection_anchor_retry_attempt == attempt
        assert request.selection_anchor is not None
        assert store.apply_window_result(
            GalleryWindowResult(
                generation=request.generation,
                first=request.view_first,
                last=request.view_first,
                rows={},
                total_count=30,
                collection_revision=20,
                requested_revision=request.collection_revision,
                selection_anchor_result=GallerySelectionAnchorResult(
                    anchor=request.selection_anchor,
                    status="retry",
                ),
                purpose=request.purpose,
                selection_anchor_retry_attempt=(
                    request.selection_anchor_retry_attempt
                ),
            )
        )

    assert [ticket.attempt for ticket in tickets if ticket is not None] == [1, 2, 3]
    assert store._selection_anchor_retry_ticket is None
    assert store._selection_anchor_retry_inflight is None
    assert store.selection_anchor_status(current.abs_path) == "resolved"
    assert session.selection_state() is MediaSelectionState.RESOLVED
    assert session.current_source() == current.abs_path
    exhausted = [item for item in events if item[0] == "selection_anchor_retry_exhausted"]
    assert len(exhausted) == 1
    assert exhausted[0][1]["collection_revision"] == 20
    assert exhausted[0][1]["resolved_from_cache"] is True
    assert "path" not in exhausted[0][1]


def test_anchor_retry_exhaustion_publishes_terminal_unresolved_state(
    monkeypatch,
) -> None:
    root = Path("/library")
    service = _FakeQueryService([], library_root=root)
    requests: list[GalleryWindowRequest] = []
    store = GalleryCollectionStore(service, library_root=root)
    store.set_window_request_handler(requests.append)
    store.load_selection(root, query=AssetQuery())
    current = scan_row_to_dto(
        root,
        "current.jpg",
        {"id": "current", "rel": "current.jpg", "media_type": 0},
    )
    assert current is not None
    store._total_count = 30
    store._collection_revision = 20
    store._row_cache[10] = current
    session = MediaSelectionSession()
    session.bind_collection(store)
    assert session.set_current_row(10) == current.abs_path
    store._row_cache.clear()
    requests.clear()
    events: list[tuple[str, dict]] = []
    monkeypatch.setattr(
        "iPhoto.gui.viewmodels.gallery_collection_store.emit_detail_event",
        lambda name, **payload: events.append((name, payload)),
    )

    store._request_async_chunk(0, 0, demand_generation=0, priority=0)
    request = requests[-1]
    for attempt in range(4):
        assert request.selection_anchor is not None
        assert store.apply_window_result(
            GalleryWindowResult(
                generation=request.generation,
                first=request.view_first,
                last=request.view_first,
                rows={},
                total_count=30,
                collection_revision=20,
                requested_revision=request.collection_revision,
                selection_anchor_result=GallerySelectionAnchorResult(
                    anchor=request.selection_anchor,
                    status="retry",
                ),
                purpose=request.purpose,
                selection_anchor_retry_attempt=(
                    request.selection_anchor_retry_attempt
                ),
            )
        )
        if attempt == 3:
            break
        ticket = store._selection_anchor_retry_ticket
        assert isinstance(ticket, GallerySelectionAnchorRetryTicket)
        assert store.retry_selection_anchor(ticket)
        request = requests[-1]

    assert store.selection_anchor_status(current.abs_path) == "unresolved"
    assert store._selection_anchor_retry_ticket is None
    assert store._selection_anchor_retry_inflight is None
    assert session.selection_state() is MediaSelectionState.ANCHOR_UNRESOLVED
    assert session.current_source() == current.abs_path
    assert session.next_row() == 11
    exhausted = [item for item in events if item[0] == "selection_anchor_retry_exhausted"]
    assert len(exhausted) == 1
    assert exhausted[0][1]["resolved_from_cache"] is False


def test_new_selection_cancels_stale_anchor_retry_ticket() -> None:
    root = Path("/library")
    service = _FakeQueryService([], library_root=root)
    requests: list[GalleryWindowRequest] = []
    store = GalleryCollectionStore(service, library_root=root)
    store.set_window_request_handler(requests.append)
    store.load_selection(root, query=AssetQuery())
    first = scan_row_to_dto(
        root,
        "first.jpg",
        {"id": "first", "rel": "first.jpg", "media_type": 0},
    )
    second = scan_row_to_dto(
        root,
        "second.jpg",
        {"id": "second", "rel": "second.jpg", "media_type": 0},
    )
    assert first is not None and second is not None
    store._total_count = 2
    store._collection_revision = 7
    store._row_cache.update({0: first, 1: second})
    store.pin_path(first.abs_path, asset_id=str(first.id), previous_row=0)
    requests.clear()
    emitted: list[GallerySelectionAnchorRetryTicket | None] = []
    store.selection_anchor_retry_requested.connect(emitted.append)

    store._request_async_chunk(0, 0, demand_generation=0, priority=0)
    request = requests[-1]
    assert request.selection_anchor is not None
    assert store.apply_window_result(
        GalleryWindowResult(
            generation=request.generation,
            first=0,
            last=0,
            rows={0: first},
            total_count=2,
            collection_revision=7,
            requested_revision=request.collection_revision,
            selection_anchor_result=GallerySelectionAnchorResult(
                anchor=request.selection_anchor,
                status="retry",
            ),
        )
    )
    stale_ticket = emitted[-1]
    assert isinstance(stale_ticket, GallerySelectionAnchorRetryTicket)

    store.pin_path(second.abs_path, asset_id=str(second.id), previous_row=1)

    assert emitted[-1] is None
    assert store.retry_selection_anchor(stale_ticket) is False
    assert store.selection_anchor_status(second.abs_path) == "resolved"


def test_row_for_path_uses_query_lookup_without_scanning_batches() -> None:
    assets = [
        Asset(
            id=str(i),
            album_id="a",
            path=Path(f"asset_{i}.jpg"),
            media_type=MediaType.IMAGE,
            size_bytes=1,
        )
        for i in range(600)
    ]
    service = _FakeQueryService(assets)
    store = GalleryCollectionStore(service, library_root=Path("."))
    store._path_cache.exists_cached = lambda path: True  # type: ignore[method-assign]

    store.load_selection(Path("."), query=AssetQuery())
    service.read_calls.clear()

    assert store.row_for_path(Path("asset_360.jpg")) == 360
    assert service.row_lookup_calls == [Path("asset_360.jpg")]
    assert service.read_calls == []


def test_pending_delete_survives_section_reload_for_aggregate_collections(tmp_path: Path) -> None:
    root = tmp_path / "Library"
    root.mkdir()
    deleted_root = root / RECENTLY_DELETED_DIR_NAME
    assets = [
        Asset(
            id="photo",
            album_id="a",
            path=Path("Album/photo.jpg"),
            parent_album_path="Album",
            media_type=MediaType.IMAGE,
            size_bytes=1,
            is_favorite=True,
        ),
        Asset(
            id="video",
            album_id="a",
            path=Path("Album/video.mov"),
            parent_album_path="Album",
            media_type=MediaType.VIDEO,
            size_bytes=1,
        ),
    ]
    service = _FakeQueryService(assets, library_root=root)
    store = GalleryCollectionStore(service, library_root=root)
    store._path_cache.exists_cached = lambda path: True  # type: ignore[method-assign]

    store.load_selection(root, query=AssetQuery())
    photo_path = root / "Album" / "photo.jpg"
    removed_rows, inserted = store.apply_optimistic_move(
        [photo_path],
        deleted_root,
        is_delete=True,
    )

    assert removed_rows == [0]
    assert inserted == []

    store.load_selection(root, query=AssetQuery())

    assert store.count() == 1
    assert [dto.id for dto in store._row_cache.values()] == ["video"]

    video_query = AssetQuery(media_types=[MediaType.VIDEO])
    store.load_selection(root, query=video_query)

    assert store.count() == 1
    assert [dto.id for dto in store._row_cache.values()] == ["video"]

    favorite_query = AssetQuery(is_favorite=True)
    store.load_selection(root, query=favorite_query)

    assert store.count() == 0
    assert store._row_cache == {}


def test_pending_delete_from_physical_album_hides_source_in_aggregate_collections(
    tmp_path: Path,
) -> None:
    root = tmp_path / "Library"
    album_root = root / "Album"
    album_root.mkdir(parents=True)
    deleted_root = root / RECENTLY_DELETED_DIR_NAME
    asset = Asset(
        id="photo",
        album_id="a",
        path=Path("Album/photo.jpg"),
        parent_album_path="Album",
        media_type=MediaType.IMAGE,
        size_bytes=1,
        is_favorite=True,
    )
    service = _FakeQueryService([asset], library_root=root)
    store = GalleryCollectionStore(service, library_root=root)
    store._path_cache.exists_cached = lambda path: True  # type: ignore[method-assign]

    store.load_selection(album_root, query=AssetQuery(album_path="Album"))
    removed_rows, inserted = store.apply_optimistic_move(
        [album_root / "photo.jpg"],
        deleted_root,
        is_delete=True,
    )

    assert removed_rows == [0]
    assert inserted == []

    store.load_selection(root, query=AssetQuery())
    assert store.count() == 0
    assert store._row_cache == {}

    store.load_selection(root, query=AssetQuery(is_favorite=True))
    assert store.count() == 0
    assert store._row_cache == {}

    store.load_selection(deleted_root, query=AssetQuery(album_path=RECENTLY_DELETED_DIR_NAME))
    dto = store.asset_at(0)
    assert store.count() == 1
    assert dto is not None
    assert dto.abs_path == deleted_root / "photo.jpg"


def test_pending_delete_is_visible_in_recently_deleted_until_backend_finishes(tmp_path: Path) -> None:
    root = tmp_path / "Library"
    root.mkdir()
    deleted_root = root / RECENTLY_DELETED_DIR_NAME
    asset = Asset(
        id="photo",
        album_id="a",
        path=Path("Album/photo.jpg"),
        parent_album_path="Album",
        media_type=MediaType.IMAGE,
        size_bytes=1,
    )
    service = _FakeQueryService([asset], library_root=root)
    store = GalleryCollectionStore(service, library_root=root)
    store._path_cache.exists_cached = lambda path: True  # type: ignore[method-assign]

    store.load_selection(root, query=AssetQuery())
    store.apply_optimistic_move([root / "Album" / "photo.jpg"], deleted_root, is_delete=True)

    trash_query = AssetQuery(album_path=RECENTLY_DELETED_DIR_NAME)
    store.load_selection(deleted_root, query=trash_query)

    dto = store.asset_at(0)
    assert store.count() == 1
    assert dto is not None
    assert dto.abs_path == deleted_root / "photo.jpg"


def test_clearing_pending_delete_allows_aggregate_row_to_return(tmp_path: Path) -> None:
    root = tmp_path / "Library"
    root.mkdir()
    deleted_root = root / RECENTLY_DELETED_DIR_NAME
    asset = Asset(
        id="photo",
        album_id="a",
        path=Path("Album/photo.jpg"),
        parent_album_path="Album",
        media_type=MediaType.IMAGE,
        size_bytes=1,
    )
    service = _FakeQueryService([asset], library_root=root)
    store = GalleryCollectionStore(service, library_root=root)
    store._path_cache.exists_cached = lambda path: True  # type: ignore[method-assign]
    source = root / "Album" / "photo.jpg"

    store.load_selection(root, query=AssetQuery())
    store.apply_optimistic_move([source], deleted_root, is_delete=True)
    assert store.clear_pending_moves_for_paths([source, deleted_root / "photo.jpg"]) is True
    store.load_selection(root, query=AssetQuery())

    assert store.count() == 1
    assert store.asset_at(0).id == "photo"


def test_pending_move_from_physical_album_shows_destination_in_aggregates(
    tmp_path: Path,
) -> None:
    root = tmp_path / "Library"
    source_root = root / "Album"
    target_root = root / "Target"
    source_root.mkdir(parents=True)
    target_root.mkdir()
    asset = Asset(
        id="photo",
        album_id="a",
        path=Path("Album/photo.jpg"),
        parent_album_path="Album",
        media_type=MediaType.IMAGE,
        size_bytes=1,
        is_favorite=True,
    )
    service = _FakeQueryService([asset], library_root=root)
    store = GalleryCollectionStore(service, library_root=root)
    store._path_cache.exists_cached = lambda path: True  # type: ignore[method-assign]

    store.load_selection(source_root, query=AssetQuery(album_path="Album"))
    removed_rows, inserted = store.apply_optimistic_move(
        [source_root / "photo.jpg"],
        target_root,
        is_delete=False,
    )

    assert removed_rows == [0]
    assert inserted == []

    store.load_selection(source_root, query=AssetQuery(album_path="Album"))
    assert store.count() == 0

    store.load_selection(target_root, query=AssetQuery(album_path="Target"))
    dto = store.asset_at(0)
    assert store.count() == 1
    assert dto is not None
    assert dto.abs_path == target_root / "photo.jpg"

    store.load_selection(root, query=AssetQuery())
    aggregate_dtos = list(store._row_cache.values())
    assert store.count() == 1
    assert [dto.abs_path for dto in aggregate_dtos] == [target_root / "photo.jpg"]

    store.load_selection(root, query=AssetQuery(is_favorite=True))
    favorite_dto = store.asset_at(0)
    assert store.count() == 1
    assert favorite_dto is not None
    assert favorite_dto.abs_path == target_root / "photo.jpg"


def test_pending_restore_shows_destination_in_album_and_aggregates(
    tmp_path: Path,
) -> None:
    root = tmp_path / "Library"
    trash_root = root / RECENTLY_DELETED_DIR_NAME
    album_root = root / "Album"
    trash_root.mkdir(parents=True)
    album_root.mkdir()
    asset = Asset(
        id="photo",
        album_id="trash",
        path=Path(f"{RECENTLY_DELETED_DIR_NAME}/photo.jpg"),
        parent_album_path=RECENTLY_DELETED_DIR_NAME,
        media_type=MediaType.IMAGE,
        size_bytes=1,
        is_favorite=True,
    )
    service = _FakeQueryService([asset], library_root=root)
    store = GalleryCollectionStore(service, library_root=root)
    store._path_cache.exists_cached = lambda path: True  # type: ignore[method-assign]

    store.load_selection(
        trash_root,
        query=AssetQuery(album_path=RECENTLY_DELETED_DIR_NAME),
    )
    removed_rows, inserted = store.apply_optimistic_move(
        [trash_root / "photo.jpg"],
        album_root,
        is_delete=False,
    )

    assert removed_rows == [0]
    assert inserted == []

    store.load_selection(
        trash_root,
        query=AssetQuery(album_path=RECENTLY_DELETED_DIR_NAME),
    )
    assert store.count() == 0

    store.load_selection(album_root, query=AssetQuery(album_path="Album"))
    album_dto = store.asset_at(0)
    assert store.count() == 1
    assert album_dto is not None
    assert album_dto.abs_path == album_root / "photo.jpg"

    store.load_selection(root, query=AssetQuery())
    aggregate_dto = store.asset_at(0)
    assert store.count() == 1
    assert aggregate_dto is not None
    assert aggregate_dto.abs_path == album_root / "photo.jpg"

    store.load_selection(root, query=AssetQuery(is_favorite=True))
    favorite_dto = store.asset_at(0)
    assert store.count() == 1
    assert favorite_dto is not None
    assert favorite_dto.abs_path == album_root / "photo.jpg"


def test_pending_restore_keeps_existing_aggregate_rows(
    tmp_path: Path,
) -> None:
    root = tmp_path / "Library"
    trash_root = root / RECENTLY_DELETED_DIR_NAME
    album_root = root / "Album"
    other_root = root / "Other"
    trash_root.mkdir(parents=True)
    album_root.mkdir()
    other_root.mkdir()
    trashed_asset = Asset(
        id="photo",
        album_id="trash",
        path=Path(f"{RECENTLY_DELETED_DIR_NAME}/photo.jpg"),
        parent_album_path=RECENTLY_DELETED_DIR_NAME,
        media_type=MediaType.IMAGE,
        size_bytes=1,
        is_favorite=True,
    )
    existing_asset = Asset(
        id="existing",
        album_id="other",
        path=Path("Other/existing.jpg"),
        parent_album_path="Other",
        media_type=MediaType.IMAGE,
        size_bytes=1,
        is_favorite=True,
    )
    service = _FakeQueryService([trashed_asset, existing_asset], library_root=root)
    store = GalleryCollectionStore(service, library_root=root)
    store._path_cache.exists_cached = lambda path: True  # type: ignore[method-assign]

    store.load_selection(
        trash_root,
        query=AssetQuery(album_path=RECENTLY_DELETED_DIR_NAME),
    )
    store.apply_optimistic_move(
        [trash_root / "photo.jpg"],
        album_root,
        is_delete=False,
    )

    store.load_selection(root, query=AssetQuery())

    aggregate_dtos = list(store._row_cache.values())
    assert store.count() == 2
    assert [dto.abs_path for dto in aggregate_dtos] == [
        other_root / "existing.jpg",
        album_root / "photo.jpg",
    ]


def test_pending_restore_does_not_duplicate_restored_database_row(
    tmp_path: Path,
) -> None:
    root = tmp_path / "Library"
    trash_root = root / RECENTLY_DELETED_DIR_NAME
    album_root = root / "Album"
    trash_root.mkdir(parents=True)
    album_root.mkdir()
    trashed_asset = Asset(
        id="trash-photo",
        album_id="trash",
        path=Path(f"{RECENTLY_DELETED_DIR_NAME}/photo.jpg"),
        parent_album_path=RECENTLY_DELETED_DIR_NAME,
        media_type=MediaType.IMAGE,
        size_bytes=1,
        is_favorite=True,
    )
    service = _FakeQueryService([trashed_asset], library_root=root)
    store = GalleryCollectionStore(service, library_root=root)
    store._path_cache.exists_cached = lambda path: True  # type: ignore[method-assign]

    store.load_selection(
        trash_root,
        query=AssetQuery(album_path=RECENTLY_DELETED_DIR_NAME),
    )
    store.apply_optimistic_move(
        [trash_root / "photo.jpg"],
        album_root,
        is_delete=False,
    )

    restored_asset = Asset(
        id="restored-different-id",
        album_id="a",
        path=Path("Album/photo.jpg"),
        parent_album_path="Album",
        media_type=MediaType.IMAGE,
        size_bytes=1,
        is_favorite=True,
    )
    service.assets.append(restored_asset)

    store.load_selection(root, query=AssetQuery())
    aggregate_dtos = list(store._row_cache.values())
    assert store.count() == 1
    assert [dto.id for dto in aggregate_dtos] == ["restored-different-id"]
    assert [dto.abs_path for dto in aggregate_dtos] == [album_root / "photo.jpg"]

    store.load_selection(album_root, query=AssetQuery(album_path="Album"))
    album_dtos = list(store._row_cache.values())
    assert store.count() == 1
    assert [dto.id for dto in album_dtos] == ["restored-different-id"]
    assert [dto.abs_path for dto in album_dtos] == [album_root / "photo.jpg"]

    store.load_selection(root, query=AssetQuery(is_favorite=True))
    favorite_dtos = list(store._row_cache.values())
    assert store.count() == 1
    assert [dto.id for dto in favorite_dtos] == ["restored-different-id"]
    assert [dto.abs_path for dto in favorite_dtos] == [album_root / "photo.jpg"]


def test_pending_delete_offsets_deep_window_after_source_before_window(tmp_path: Path) -> None:
    root = tmp_path / "Library"
    root.mkdir()
    deleted_root = root / RECENTLY_DELETED_DIR_NAME
    assets = [
        Asset(
            id=f"asset{i}",
            album_id="a",
            path=Path(f"Album/asset{i}.jpg"),
            parent_album_path="Album",
            media_type=MediaType.IMAGE,
            size_bytes=1,
        )
        for i in range(500)
    ]
    service = _FakeQueryService(assets, library_root=root)
    store = GalleryCollectionStore(service, library_root=root)
    store._path_cache.exists_cached = lambda path: True  # type: ignore[method-assign]

    store.load_selection(root, query=AssetQuery())
    store.apply_optimistic_move(
        [root / "Album" / "asset0.jpg"],
        deleted_root,
        is_delete=True,
    )
    store.load_selection(root, query=AssetQuery())
    service.read_calls.clear()

    assert store.ensure_row_loaded(350) is True

    dto = store.asset_at(350)
    assert dto is not None
    assert dto.id == "asset351"
    assert service.read_calls[-1][0] == 350


def test_row_for_path_accounts_for_pending_sources_before_raw_row(tmp_path: Path) -> None:
    root = tmp_path / "Library"
    root.mkdir()
    deleted_root = root / RECENTLY_DELETED_DIR_NAME
    assets = [
        Asset(
            id=f"asset{i}",
            album_id="a",
            path=Path(f"Album/asset{i}.jpg"),
            parent_album_path="Album",
            media_type=MediaType.IMAGE,
            size_bytes=1,
        )
        for i in range(5)
    ]
    service = _FakeQueryService(assets, library_root=root)
    store = GalleryCollectionStore(service, library_root=root)
    store._path_cache.exists_cached = lambda path: True  # type: ignore[method-assign]
    source = root / "Album" / "asset0.jpg"

    store.load_selection(root, query=AssetQuery())
    store.apply_optimistic_move([source], deleted_root, is_delete=True)
    store.load_selection(root, query=AssetQuery())

    assert store.row_for_path(source) is None
    assert store.row_for_path(root / "Album" / "asset4.jpg") == 3


def test_pending_delete_from_physical_album_offsets_aggregate_deep_window(
    tmp_path: Path,
) -> None:
    root = tmp_path / "Library"
    album_root = root / "Album"
    album_root.mkdir(parents=True)
    deleted_root = root / RECENTLY_DELETED_DIR_NAME
    assets = [
        Asset(
            id=f"asset{i}",
            album_id="a",
            path=Path(f"Album/asset{i}.jpg"),
            parent_album_path="Album",
            media_type=MediaType.IMAGE,
            size_bytes=1,
        )
        for i in range(500)
    ]
    service = _FakeQueryService(assets, library_root=root)
    store = GalleryCollectionStore(service, library_root=root)
    store._path_cache.exists_cached = lambda path: True  # type: ignore[method-assign]

    store.load_selection(album_root, query=AssetQuery(album_path="Album"))
    store.apply_optimistic_move(
        [album_root / "asset0.jpg"],
        deleted_root,
        is_delete=True,
    )
    store.load_selection(root, query=AssetQuery())
    service.read_calls.clear()

    assert store.ensure_row_loaded(350) is True

    dto = store.asset_at(350)
    assert dto is not None
    assert dto.id == "asset351"
    assert service.read_calls[-1][0] == 350
    assert store.row_for_path(root / "Album" / "asset351.jpg") == 350


def test_prioritize_rows_loads_deep_window_without_sync_asset_at_fetch() -> None:
    assets = [
        Asset(
            id=str(i),
            album_id="a",
            path=Path(f"asset_{i}.jpg"),
            media_type=MediaType.IMAGE,
            size_bytes=1,
        )
        for i in range(10_000)
    ]
    service = _FakeQueryService(assets)
    store = GalleryCollectionStore(service, library_root=Path("."))
    store._path_cache.exists_cached = lambda path: True  # type: ignore[method-assign]

    store.load_selection(Path("."), query=AssetQuery())
    store.prioritize_rows(7_000, 7_060)

    assert store._window_range is not None
    assert store._window_range[0] <= 7_000 <= store._window_range[1]
    assert 7_000 in store._row_cache
    assert store._row_cache[7_000].rel_path == Path("asset_7000.jpg")


def test_prioritize_rows_emits_window_update_without_full_refresh_when_count_unchanged() -> None:
    assets = [
        Asset(
            id=str(i),
            album_id="a",
            path=Path(f"asset_{i}.jpg"),
            media_type=MediaType.IMAGE,
            size_bytes=1,
        )
        for i in range(1_000)
    ]
    service = _FakeQueryService(assets)
    store = GalleryCollectionStore(service, library_root=Path("."))
    store._path_cache.exists_cached = lambda path: True  # type: ignore[method-assign]

    store.load_selection(Path("."), query=AssetQuery())
    data_events: list[object] = []
    window_events: list[tuple[int, int]] = []
    store.data_changed.connect(lambda: data_events.append(object()))
    store.window_changed.connect(lambda first, last: window_events.append((first, last)))

    store.prioritize_rows(600, 660)

    assert data_events == []
    assert window_events
    assert store._window_range is not None
    assert store._window_range[0] <= 600 <= store._window_range[1]


def test_ensure_row_loaded_fetches_bounded_deep_window() -> None:
    assets = [
        Asset(
            id=str(i),
            album_id="a",
            path=Path(f"asset_{i}.jpg"),
            media_type=MediaType.IMAGE,
            size_bytes=1,
        )
        for i in range(10_000)
    ]
    service = _FakeQueryService(assets)
    store = GalleryCollectionStore(service, library_root=Path("."))
    store._path_cache.exists_cached = lambda path: True  # type: ignore[method-assign]

    store.load_selection(Path("."), query=AssetQuery())
    service.read_calls.clear()

    assert store.ensure_row_loaded(7_000) is True

    assert store._window_range is not None
    assert store._window_range[0] <= 7_000 <= store._window_range[1]
    assert store.asset_at(7_000).rel_path == Path("asset_7000.jpg")
    assert service.read_calls
    assert service.read_calls[-1][1] <= store.MAX_WINDOW_SIZE


def test_prioritize_rows_clamps_oversized_visible_range_to_bounded_window() -> None:
    assets = [
        Asset(
            id=str(i),
            album_id="a",
            path=Path(f"asset_{i}.jpg"),
            media_type=MediaType.IMAGE,
            size_bytes=1,
        )
        for i in range(10_000)
    ]
    service = _FakeQueryService(assets)
    store = GalleryCollectionStore(service, library_root=Path("."))
    store._path_cache.exists_cached = lambda path: True  # type: ignore[method-assign]

    store.load_selection(Path("."), query=AssetQuery())
    service.read_calls.clear()
    store.prioritize_rows(7_000, 9_999)

    assert store._window_range == (7_000, 8_999)
    assert service.read_calls[-1] == (7_000, store.MAX_WINDOW_SIZE)
    assert len(store._row_cache) == store.MAX_WINDOW_SIZE


def test_window_fetch_failure_does_not_block_later_visible_range_requests() -> None:
    assets = [
        Asset(
            id=str(i),
            album_id="a",
            path=Path(f"asset_{i}.jpg"),
            media_type=MediaType.IMAGE,
            size_bytes=1,
        )
        for i in range(10_000)
    ]
    service = _FailingOnceQueryService(assets, fail_offset=6_000)
    store = GalleryCollectionStore(service, library_root=Path("."))
    store._path_cache.exists_cached = lambda path: True  # type: ignore[method-assign]

    store.load_selection(Path("."), query=AssetQuery())
    store.prioritize_rows(7_000, 7_060)

    assert service.failed is True
    assert 7_000 not in store._row_cache

    store.prioritize_rows(7_200, 7_260)

    assert 7_200 in store._row_cache
    assert store._row_cache[7_200].rel_path == Path("asset_7200.jpg")


def test_ensure_row_loaded_recovers_after_deep_window_failure() -> None:
    assets = [
        Asset(
            id=str(i),
            album_id="a",
            path=Path(f"asset_{i}.jpg"),
            media_type=MediaType.IMAGE,
            size_bytes=1,
        )
        for i in range(10_000)
    ]
    service = _FailingOnceQueryService(assets, fail_offset=6_000)
    store = GalleryCollectionStore(service, library_root=Path("."))
    store._path_cache.exists_cached = lambda path: True  # type: ignore[method-assign]

    store.load_selection(Path("."), query=AssetQuery())

    assert store.ensure_row_loaded(7_000) is False
    assert service.failed is True

    assert store.ensure_row_loaded(7_200) is True
    assert store.asset_at(7_200).rel_path == Path("asset_7200.jpg")


def test_reload_current_selection_replays_query_after_query_service_rebind(tmp_path: Path) -> None:
    first_query_service = _FakeQueryService(
        [
            Asset(
                id="1",
                album_id="a",
                path=Path("first.jpg"),
                media_type=MediaType.IMAGE,
                size_bytes=1,
            )
        ]
    )
    second_query_service = _FakeQueryService(
        [
            Asset(
                id="1",
                album_id="a",
                path=Path("first.jpg"),
                media_type=MediaType.IMAGE,
                size_bytes=1,
            ),
            Asset(
                id="2",
                album_id="a",
                path=Path("second.jpg"),
                media_type=MediaType.IMAGE,
                size_bytes=1,
            ),
        ]
    )
    store = GalleryCollectionStore(first_query_service, library_root=tmp_path)
    store._path_cache.exists_cached = lambda path: True  # type: ignore[method-assign]

    store.load_selection(tmp_path, query=AssetQuery())
    assert store.count() == 1

    store.rebind_asset_query_service(second_query_service, tmp_path)
    store.reload_current_selection()

    assert store.count() == 2


def test_reload_current_selection_replays_direct_assets_after_rebind(tmp_path: Path) -> None:
    library_root = tmp_path / "Library"
    library_root.mkdir()
    asset_path = library_root / "cluster.jpg"
    asset_path.write_bytes(b"cluster")
    store = GalleryCollectionStore(_FakeQueryService([]), library_root=library_root)

    direct_assets = [
        GeotaggedAsset(
            library_relative="cluster.jpg",
            album_relative="cluster.jpg",
            absolute_path=asset_path,
            album_path=library_root,
            asset_id="cluster-1",
            latitude=48.0,
            longitude=2.0,
            is_image=True,
            is_video=False,
            still_image_time=None,
            duration=None,
            location_name="Paris",
            live_photo_group_id=None,
            live_partner_rel=None,
        )
    ]

    store.load_selection(library_root, direct_assets=direct_assets, library_root=library_root)
    next_library_root = tmp_path / "OtherLibrary"
    store.rebind_asset_query_service(_FakeQueryService([]), next_library_root)
    store.reload_current_selection()

    assert store.count() == 1
    assert store.row_for_path(asset_path) == 0


def test_asset_id_query_reads_people_cluster_rows_through_query_service(
    tmp_path: Path,
) -> None:
    root = tmp_path / "Library"
    root.mkdir()
    assets = [
        Asset(
            id="asset-a",
            album_id="a",
            path=Path("a.jpg"),
            media_type=MediaType.IMAGE,
            size_bytes=1,
        ),
        Asset(
            id="asset-b",
            album_id="a",
            path=Path("b.jpg"),
            media_type=MediaType.IMAGE,
            size_bytes=1,
        ),
    ]
    store = GalleryCollectionStore(
        _FakeQueryService(assets, library_root=root),
        library_root=root,
    )
    store._path_cache.exists_cached = lambda path: True  # type: ignore[method-assign]

    store.load_selection(root, query=AssetQuery(asset_ids=["asset-b"]))

    dto = store.asset_at(0)
    assert store.count() == 1
    assert dto is not None
    assert dto.id == "asset-b"
    assert dto.rel_path == Path("b.jpg")


def test_handle_scan_batch_refreshes_when_new_row_sorts_into_visible_window(tmp_path: Path) -> None:
    root = tmp_path / "Library"
    root.mkdir()
    base_dt = datetime(2024, 1, 1, 12, 0, 0)
    assets = [
        Asset(
            id=f"{1000 - i}",
            album_id="a",
            path=Path(f"asset_{i}.jpg"),
            media_type=MediaType.IMAGE,
            size_bytes=1,
            created_at=base_dt - timedelta(minutes=i),
        )
        for i in range(240)
    ]
    store = GalleryCollectionStore(_FakeQueryService(assets, library_root=root), library_root=root)
    store._path_cache.exists_cached = lambda path: True  # type: ignore[method-assign]
    store.set_active_root(root)
    store.load_selection(root, query=AssetQuery())
    store.prioritize_rows(120, 140)

    visible_rows = [store._row_cache[row] for row in range(120, 141) if row in store._row_cache]
    midpoint = visible_rows[len(visible_rows) // 2]

    refreshed = []
    store.data_changed.connect(lambda: refreshed.append(True))
    store.handle_scan_batch(
        SimpleNamespace(
            root=root,
            rows=[
                {
                    "rel": "new_visible.jpg",
                    "id": "scan-1",
                    "dt": midpoint.created_at.isoformat(),
                }
            ],
        )
    )

    assert refreshed


def test_handle_scan_batch_refreshes_empty_initial_window(tmp_path: Path) -> None:
    root = tmp_path / "Library"
    root.mkdir()
    query_service = _FakeQueryService([], library_root=root)
    store = GalleryCollectionStore(query_service, library_root=root)
    store._path_cache.exists_cached = lambda path: True  # type: ignore[method-assign]
    store.set_active_root(root)
    store.load_selection(root, query=AssetQuery())

    assert store.count() == 0
    assert store.snapshot_signature()[1] is None

    query_service.assets.append(
        Asset(
            id="scan-new",
            album_id="a",
            path=Path("new_asset.jpg"),
            media_type=MediaType.IMAGE,
            size_bytes=1,
            created_at=datetime(2024, 1, 1, 12, 0, 0),
        )
    )

    store.handle_scan_batch(
        SimpleNamespace(
            root=root,
            collection_revision=2,
            rows=[
                {
                    "rel": "new_asset.jpg",
                    "id": "scan-new",
                    "thumbnail_state": "ready",
                    "thumb_cache_key": "thumb-new",
                }
            ],
        )
    )

    assert store.count() == 1
    assert store.asset_at(0) is not None


def test_scan_batch_library_relative_rel_does_not_double_prefix_in_library_view(
    tmp_path: Path,
) -> None:
    root = tmp_path / "Library"
    album_root = root / "Album"
    album_root.mkdir(parents=True)
    query_service = _FakeQueryService([], library_root=root)
    store = GalleryCollectionStore(query_service, library_root=root)
    store._path_cache.exists_cached = lambda path: True  # type: ignore[method-assign]
    store.load_selection(root, query=AssetQuery())

    batch = SimpleNamespace(
        root=album_root,
        collection_revision=2,
        rows=[
            {
                "rel": "Album/a.jpg",
                "id": "scan-new",
                "thumbnail_state": "ready",
                "thumb_cache_key": "thumb-new",
            }
        ],
    )

    assert store.record_scan_batch(batch) is True
    assert store._pending_scan_rels == {"Album/a.jpg"}

    query_service.assets.append(
        Asset(
            id="scan-new",
            album_id="a",
            path=Path("Album/a.jpg"),
            parent_album_path="Album",
            media_type=MediaType.IMAGE,
            size_bytes=1,
            created_at=datetime(2024, 1, 1, 12, 0, 0),
        )
    )
    store.flush_pending_scan_refresh()

    dto = store.asset_at(0)
    assert store.count() == 1
    assert dto is not None
    assert dto.rel_path == Path("Album/a.jpg")


def test_scan_batch_album_relative_rel_maps_to_library_view_rel(
    tmp_path: Path,
) -> None:
    root = tmp_path / "Library"
    album_root = root / "Album"
    album_root.mkdir(parents=True)
    query_service = _FakeQueryService([], library_root=root)
    store = GalleryCollectionStore(query_service, library_root=root)
    store._path_cache.exists_cached = lambda path: True  # type: ignore[method-assign]
    store.load_selection(root, query=AssetQuery())

    batch = SimpleNamespace(
        root=album_root,
        collection_revision=2,
        rows=[
            {
                "rel": "a.jpg",
                "id": "scan-new",
                "thumbnail_state": "ready",
                "thumb_cache_key": "thumb-new",
            }
        ],
    )

    assert store.record_scan_batch(batch) is True
    assert store._pending_scan_rels == {"Album/a.jpg"}

    query_service.assets.append(
        Asset(
            id="scan-new",
            album_id="a",
            path=Path("Album/a.jpg"),
            parent_album_path="Album",
            media_type=MediaType.IMAGE,
            size_bytes=1,
            created_at=datetime(2024, 1, 1, 12, 0, 0),
        )
    )
    store.flush_pending_scan_refresh()

    dto = store.asset_at(0)
    assert store.count() == 1
    assert dto is not None
    assert dto.rel_path == Path("Album/a.jpg")


def test_scan_batch_library_relative_rel_maps_to_album_view_rel(
    tmp_path: Path,
) -> None:
    root = tmp_path / "Library"
    album_root = root / "Album"
    album_root.mkdir(parents=True)
    query_service = _FakeQueryService([], library_root=root)
    store = GalleryCollectionStore(query_service, library_root=root)
    store._path_cache.exists_cached = lambda path: True  # type: ignore[method-assign]
    store.load_selection(album_root, query=AssetQuery(album_path="Album"))

    batch = SimpleNamespace(
        root=album_root,
        collection_revision=2,
        rows=[
            {
                "rel": "Album/a.jpg",
                "id": "scan-new",
                "thumbnail_state": "ready",
                "thumb_cache_key": "thumb-new",
            }
        ],
    )

    assert store.record_scan_batch(batch) is True
    assert store._pending_scan_rels == {"a.jpg"}

    query_service.assets.append(
        Asset(
            id="scan-new",
            album_id="a",
            path=Path("Album/a.jpg"),
            parent_album_path="Album",
            media_type=MediaType.IMAGE,
            size_bytes=1,
            created_at=datetime(2024, 1, 1, 12, 0, 0),
        )
    )
    store.flush_pending_scan_refresh()

    dto = store.asset_at(0)
    assert store.count() == 1
    assert dto is not None
    assert dto.rel_path == Path("a.jpg")


def test_handle_scan_finished_refreshes_count_outside_top_visible_window(tmp_path: Path) -> None:
    root = tmp_path / "Library"
    root.mkdir()
    base_dt = datetime(2024, 1, 1, 12, 0, 0)
    assets = [
        Asset(
            id=f"{1000 - i}",
            album_id="a",
            path=Path(f"asset_{i}.jpg"),
            media_type=MediaType.IMAGE,
            size_bytes=1,
            created_at=base_dt - timedelta(minutes=i),
        )
        for i in range(240)
    ]
    query_service = _FakeQueryService(assets, library_root=root)
    store = GalleryCollectionStore(query_service, library_root=root)
    store._path_cache.exists_cached = lambda path: True  # type: ignore[method-assign]
    store.set_active_root(root)
    store.load_selection(root, query=AssetQuery())
    store.prioritize_rows(120, 140)

    observed_counts: list[tuple[int, int]] = []
    store.count_changed.connect(lambda old, new: observed_counts.append((old, new)))

    query_service.assets.insert(
        0,
        Asset(
            id="scan-new",
            album_id="a",
            path=Path("new_asset.jpg"),
            media_type=MediaType.IMAGE,
            size_bytes=1,
            created_at=base_dt + timedelta(minutes=5),
        ),
    )

    store.handle_scan_finished(root, True)

    assert store.count() == 241
    assert observed_counts == [(240, 241)]


def test_mid_scroll_rescan_updates_gallery_before_scan_finished(tmp_path: Path) -> None:
    root = tmp_path / "Library"
    root.mkdir()
    base_dt = datetime(2024, 1, 1, 12, 0, 0)
    assets = [
        Asset(
            id=f"{1000 - i}",
            album_id="a",
            path=Path(f"asset_{i}.jpg"),
            media_type=MediaType.IMAGE,
            size_bytes=1,
            created_at=base_dt - timedelta(minutes=i),
        )
        for i in range(240)
    ]
    query_service = _FakeQueryService(assets, library_root=root)
    store = GalleryCollectionStore(query_service, library_root=root)
    store._path_cache.exists_cached = lambda path: True  # type: ignore[method-assign]
    store.set_active_root(root)
    store.load_selection(root, query=AssetQuery())
    store.prioritize_rows(120, 140)

    query_service.assets.insert(
        0,
        Asset(
            id="scan-new",
            album_id="a",
            path=Path("new_asset.jpg"),
            media_type=MediaType.IMAGE,
            size_bytes=1,
            created_at=base_dt + timedelta(minutes=5),
        ),
    )

    store.handle_scan_batch(
        SimpleNamespace(
            root=root,
            rows=[
                {
                    "rel": "new_asset.jpg",
                    "id": "scan-new",
                    "dt": (base_dt + timedelta(minutes=5)).isoformat(),
                }
            ],
        )
    )

    assert store.count() == 241

    store.handle_scan_finished(root, True)

    assert store.count() == 241
    visible_dto = store.asset_at(120)
    assert visible_dto is not None
    assert visible_dto.rel_path == Path("asset_119.jpg")
    assert store.asset_at(0) is None
