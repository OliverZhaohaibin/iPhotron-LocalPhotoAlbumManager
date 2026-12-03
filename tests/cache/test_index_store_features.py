from __future__ import annotations

import unicodedata
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path
from threading import Event
from unittest.mock import patch

import pytest

from iPhoto.cache.index_store import IndexStore
from iPhoto.cache.index_store.queries import QueryBuilder
from iPhoto.config import RECENTLY_DELETED_DIR_NAME
from iPhoto.domain.models.query import (
    CollectionQuery,
    CollectionType,
    PageCursor,
    SortDirection,
)
from iPhoto.infrastructure.services.thumbnail_artifact import thumbnail_revision


@pytest.fixture
def store(tmp_path: Path) -> IndexStore:
    return IndexStore(tmp_path)

def test_sync_favorites(store: IndexStore) -> None:
    """Test synchronizing favorites from a list."""
    rows = [
        {"rel": "a.jpg", "is_favorite": 0},
        {"rel": "b.jpg", "is_favorite": 1},
        {"rel": "c.jpg", "is_favorite": 0},
    ]
    store.write_rows(rows)

    # Sync: a=Fav, b=NotFav, c=NotFav
    store.sync_favorites(["a.jpg"])

    data = {r["rel"]: r["is_favorite"] for r in store.read_all()}
    assert data["a.jpg"] == 1
    assert data["b.jpg"] == 0
    assert data["c.jpg"] == 0


def test_unpaired_live_candidate_lookup_is_indexed_and_chunked(store: IndexStore) -> None:
    store.write_rows([
        {"rel": "Album/new.mov", "content_id": " \tStraße-ID\n"},
        {"rel": "Album/paired.mov", "content_id": "strasse-id", "live_partner_rel": "old.jpg"},
        {"rel": "Album/deleted.mov", "content_id": "strasse-id", "is_deleted": 1},
    ])

    rows = store.get_unpaired_live_candidates([*(f"id-{i}" for i in range(1000)), "STRASSE-ID"])

    assert set(rows) == {"Album/new.mov"}
    with store.transaction() as conn:
        plan = conn.execute(
            "EXPLAIN QUERY PLAN SELECT * FROM assets WHERE content_id_key IN (?) "
            "AND is_deleted = 0 AND COALESCE(live_partner_rel, '') = ''",
            ("strasse-id",),
        ).fetchall()
    assert any("idx_assets_live_content_id" in str(row) for row in plan)


def test_v4_migration_backfills_live_content_identifiers(tmp_path: Path) -> None:
    store = IndexStore(tmp_path)
    store.write_rows([{"rel": "old.mov", "content_id": " \tStraße-ID\n", "is_favorite": 1}])
    with store.transaction() as conn:
        conn.execute("DROP INDEX idx_assets_live_content_id")
        conn.execute("ALTER TABLE assets DROP COLUMN content_id_key")
        conn.execute("PRAGMA user_version = 4")

    migrated = IndexStore(tmp_path)

    rows = migrated.get_unpaired_live_candidates(["STRASSE-ID"])
    assert set(rows) == {"old.mov"}
    assert rows["old.mov"]["content_id"] == " \tStraße-ID\n"
    assert rows["old.mov"]["is_favorite"] == 1

def test_sync_favorites_invalid_paths(store: IndexStore) -> None:
    """Test syncing with paths not in the DB (should be ignored)."""
    rows = [{"rel": "a.jpg", "is_favorite": 0}]
    store.write_rows(rows)

    store.sync_favorites(["a.jpg", "missing.jpg"])

    data = {r["rel"]: r["is_favorite"] for r in store.read_all()}
    assert data["a.jpg"] == 1
    # missing.jpg is ignored

def test_sync_favorites_generator(store: IndexStore) -> None:
    """Test syncing with a generator (verify list conversion fix)."""
    rows = [{"rel": "a.jpg", "is_favorite": 0}]
    store.write_rows(rows)

    gen = (x for x in ["a.jpg"])
    store.sync_favorites(gen)

    data = {r["rel"]: r["is_favorite"] for r in store.read_all()}
    assert data["a.jpg"] == 1

def test_set_favorite_status(store: IndexStore) -> None:
    """Test efficient single-item toggle."""
    rows = [{"rel": "a.jpg", "is_favorite": 0}]
    store.write_rows(rows)

    store.set_favorite_status("a.jpg", True)
    data = {r["rel"]: r["is_favorite"] for r in store.read_all()}
    assert data["a.jpg"] == 1

    store.set_favorite_status("a.jpg", False)
    data = {r["rel"]: r["is_favorite"] for r in store.read_all()}
    assert data["a.jpg"] == 0

def test_read_geometry_only(store: IndexStore) -> None:
    """Test lightweight fetching with columns and filtering."""
    rows = [
        {"rel": "video.mov", "media_type": 1, "is_favorite": 0, "dt": "2023-01-01"},
        {
            "rel": "photo.jpg",
            "media_type": 0,
            "is_favorite": 1,
            "dt": "2023-01-02",
            "source_mtime_ns": 123456,
            "image_orientation": 6,
        },
        {"rel": "live.jpg", "media_type": 0, "is_favorite": 0, "live_partner_rel": "live.mov", "dt": "2023-01-03"},
    ]
    store.write_rows(rows)

    # 1. Fetch All
    results = list(store.read_geometry_only(sort_by_date=True))
    assert len(results) == 3
    # Check fields
    assert "aspect_ratio" in results[0]
    assert "year" in results[0]
    assert "mime" in results[0]
    photo = next(row for row in results if row["rel"] == "photo.jpg")
    assert photo["source_mtime_ns"] == 123456
    assert photo["image_orientation"] == 6
    # Verify sorting (dt DESC)
    assert results[0]["rel"] == "live.jpg"
    assert results[1]["rel"] == "photo.jpg"
    assert results[2]["rel"] == "video.mov"

    # 2. Filter Videos
    videos = list(store.read_geometry_only(filter_params={"filter_mode": "videos"}))
    assert len(videos) == 1
    assert videos[0]["rel"] == "video.mov"

    # 3. Filter Live
    live = list(store.read_geometry_only(filter_params={"filter_mode": "live"}))
    assert len(live) == 1
    assert live[0]["rel"] == "live.jpg"

    # 4. Filter Favorites
    favs = list(store.read_geometry_only(filter_params={"filter_mode": "favorites"}))
    assert len(favs) == 1
    assert favs[0]["rel"] == "photo.jpg"

    # 5. Invalid Filter
    with pytest.raises(ValueError, match="Invalid filter_mode"):
        list(store.read_geometry_only(filter_params={"filter_mode": "invalid"}))

    # 6. Invalid Media Type
    with pytest.raises(ValueError, match="Invalid media_type"):
        list(store.read_geometry_only(filter_params={"media_type": "string"}))

def test_read_geometry_only_sorting(store: IndexStore) -> None:
    """Verify detailed sorting behavior."""
    rows = [
        {"rel": "a.jpg", "dt": "2023-01-01T10:00:00Z"},
        {"rel": "b.jpg", "dt": "2023-01-01T11:00:00Z"}, # Newer
        {"rel": "c.jpg", "dt": None}, # Nulls last
    ]
    store.write_rows(rows)

    results = list(store.read_geometry_only(sort_by_date=True))
    rels = [r["rel"] for r in results]
    assert rels == ["b.jpg", "a.jpg", "c.jpg"]


def test_collection_query_sql_pushdown_filters_visible_media_rows(store: IndexStore) -> None:
    base = datetime(2024, 1, 1)
    rows = []
    for index in range(6):
        timestamp = base + timedelta(seconds=index)
        rows.append(
            {
                "rel": f"Album/photo-{index}.jpg",
                "id": f"asset-{index}",
                "dt": timestamp.isoformat(),
                "ts": int(timestamp.timestamp() * 1_000_000),
                "parent_album_path": "Album",
                "media_type": 1 if index == 1 else 0,
                "is_favorite": 1 if index in {2, 3} else 0,
                "gps": {"lat": 1.0, "lon": 2.0} if index == 3 else None,
                "thumbnail_state": "pending" if index == 4 else "ready",
                "thumb_cache_key": f"thumb-{index}" if index != 4 else None,
                "live_role": 1 if index == 5 else 0,
            }
        )
    store.write_rows(rows)

    favorites = CollectionQuery(collection_type=CollectionType.FAVORITES)
    assert store.count_collection(favorites) == 2
    assert [row["id"] for row in store.read_collection_window(favorites, 0, 10).rows] == [
        "asset-3",
        "asset-2",
    ]

    videos = CollectionQuery(collection_type=CollectionType.VIDEOS)
    assert [row["id"] for row in store.read_collection_page(videos, limit=10).rows] == [
        "asset-1"
    ]

    gps = CollectionQuery(collection_type=CollectionType.MAP, has_gps=True)
    assert [row["id"] for row in store.read_collection_window(gps, 0, 10).rows] == [
        "asset-3"
    ]

    all_photos = CollectionQuery(collection_type=CollectionType.ALL_PHOTOS)
    assert [row["id"] for row in store.read_collection_window(all_photos, 0, 10).rows] == [
        "asset-3",
        "asset-2",
        "asset-1",
        "asset-0",
    ]


def test_update_asset_geodata_updates_map_collection_membership(store: IndexStore) -> None:
    store.write_rows(
        [
            {
                "rel": "photo.jpg",
                "id": "photo",
                "ts": 1,
                "thumbnail_state": "ready",
                "thumb_cache_key": "thumb-photo",
            }
        ]
    )
    query = CollectionQuery(collection_type=CollectionType.MAP, has_gps=True)

    assert store.count_collection(query) == 0

    store.update_asset_geodata(
        "photo.jpg",
        gps={"lat": 48.137154, "lon": 11.576124},
        location="Munich",
    )

    assert store.count_collection(query) == 1
    assert store.get_rows_by_rels(["photo.jpg"])["photo.jpg"]["has_gps"] == 1


def test_ready_row_requires_thumbnail_payload(store: IndexStore) -> None:
    base = datetime(2024, 1, 1)
    store.write_rows(
        [
            {
                "rel": "ready.jpg",
                "id": "ready",
                "dt": base.isoformat(),
                "ts": int(base.timestamp() * 1_000_000),
                "media_type": 0,
                "thumbnail_state": "ready",
                "thumb_cache_key": "thumb-ready",
            },
            {
                "rel": "no-thumb.jpg",
                "id": "no-thumb",
                "dt": (base + timedelta(seconds=1)).isoformat(),
                "ts": int((base + timedelta(seconds=1)).timestamp() * 1_000_000),
                "media_type": 0,
                "thumbnail_state": "ready",
            },
        ]
    )

    rows = store.read_collection_window(CollectionQuery(), 0, 10).rows
    assert [row["id"] for row in rows] == ["ready"]

    ready_rows = store.read_collection_window(
        CollectionQuery(min_thumbnail_state="ready"),
        0,
        10,
    ).rows
    assert [row["id"] for row in ready_rows] == ["ready"]
    assert store.get_rows_by_rels(["no-thumb.jpg"])["no-thumb.jpg"]["thumbnail_state"] == "stale"


def test_old_style_rows_without_thumbnail_key_are_backfill_candidates(
    store: IndexStore,
) -> None:
    base = datetime(2024, 1, 1)
    store.write_rows(
        [
            {
                "rel": "old-library.jpg",
                "id": "old",
                "dt": base.isoformat(),
                "ts": int(base.timestamp() * 1_000_000),
                "media_type": 0,
            }
        ]
    )

    rows = store.read_collection_window(CollectionQuery(), 0, 10).rows
    assert rows == []
    candidates = store.read_thumbnail_backfill_candidates(CollectionQuery(), 0, 10)
    assert [row["id"] for row in candidates] == ["old"]
    assert candidates[0]["thumbnail_state"] == "stale"


def _thumbnail_backfill_row(
    index: int,
    *,
    stale: bool,
    album: str | None = None,
) -> dict:
    base = datetime(2024, 1, 1)
    timestamp = base + timedelta(seconds=index)
    rel = f"asset-{index:05d}.jpg"
    if album:
        rel = f"{album}/{rel}"
    return {
        "rel": rel,
        "id": f"asset-{index:05d}",
        "parent_album_path": album or "",
        "dt": timestamp.isoformat(),
        "ts": int(timestamp.timestamp() * 1_000_000),
        "media_type": 0,
        "thumbnail_state": "stale" if stale else "ready",
        "thumb_cache_key": None if stale else f"thumb-{index}",
    }


def test_thumbnail_backfill_candidates_use_visible_window_bounds(
    store: IndexStore,
) -> None:
    store.write_rows(
        _thumbnail_backfill_row(index, stale=index % 10 == 0)
        for index in range(100)
    )
    query = CollectionQuery()

    ready_window = store.read_collection_window(query, 50, 10).rows
    candidates = store.read_thumbnail_backfill_candidates(query, 50, 10)

    assert [row["id"] for row in ready_window] == [
        "asset-00044",
        "asset-00043",
        "asset-00042",
        "asset-00041",
        "asset-00039",
        "asset-00038",
        "asset-00037",
        "asset-00036",
        "asset-00035",
        "asset-00034",
    ]
    assert [row["id"] for row in candidates] == ["asset-00040"]


def test_thumbnail_backfill_continues_after_ready_collection_tail(
    store: IndexStore,
) -> None:
    store.write_rows(
        _thumbnail_backfill_row(index, stale=True)
        for index in range(500)
    )
    query = CollectionQuery()

    first_candidates = store.read_thumbnail_backfill_candidates(query, 0, 300)
    for row in first_candidates:
        store.update_thumbnail_ready(
            row["rel"],
            thumb_cache_key=f"ready-{row['id']}",
        )

    second_candidates = store.read_thumbnail_backfill_candidates(query, 0, 300)

    assert len(first_candidates) == 300
    assert len(second_candidates) == 200
    assert {row["rel"] for row in first_candidates}.isdisjoint(
        row["rel"] for row in second_candidates
    )


def test_thumbnail_backfill_top_window_includes_rows_before_first_ready(
    store: IndexStore,
) -> None:
    store.write_rows(
        [
            _thumbnail_backfill_row(100, stale=True),
            _thumbnail_backfill_row(99, stale=False),
            _thumbnail_backfill_row(98, stale=False),
        ]
    )
    query = CollectionQuery()

    candidates = store.read_thumbnail_backfill_candidates(query, 0, 2)

    assert [row["id"] for row in candidates] == ["asset-00100"]


def test_thumbnail_backfill_candidates_follow_visible_window_with_stale_rows(
    store: IndexStore,
) -> None:
    store.write_rows(
        [
            _thumbnail_backfill_row(100, stale=True),
            _thumbnail_backfill_row(99, stale=False),
            _thumbnail_backfill_row(98, stale=False),
            _thumbnail_backfill_row(97, stale=True),
            _thumbnail_backfill_row(96, stale=True),
        ]
    )
    query = CollectionQuery(min_thumbnail_state=None)

    visible_window = store.read_collection_window(query, 2, 2).rows
    candidates = store.read_thumbnail_backfill_candidates(query, 2, 2)

    assert [f"{row['id']}:{row['thumbnail_state']}" for row in visible_window] == [
        "asset-00098:ready",
        "asset-00097:stale",
    ]
    assert [row["id"] for row in candidates] == ["asset-00097"]


def test_thumbnail_backfill_deep_window_uses_visible_sort_range(
    store: IndexStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store.write_rows(
        _thumbnail_backfill_row(index, stale=index % 10 == 0, album="Album")
        for index in range(10_000)
    )
    query = CollectionQuery(collection_type=CollectionType.ALBUM, album_path="Album")
    monkeypatch.setattr(
        store,
        "read_all",
        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("read_all called")),
    )

    ready_window = store.read_collection_window(query, 7_000, 60).rows
    candidates = store.read_thumbnail_backfill_candidates(query, 7_000, 60)

    top_ts = ready_window[0]["sort_ts"]
    bottom_ts = ready_window[-1]["sort_ts"]
    assert candidates
    assert all(row["thumbnail_state"] == "stale" for row in candidates)
    assert all(bottom_ts <= row["sort_ts"] <= top_ts for row in candidates)


def test_pending_failed_stale_rows_are_hidden_from_gallery_collection(store: IndexStore) -> None:
    base = datetime(2024, 1, 1)
    store.write_rows(
        {
            "rel": f"{state}.jpg",
            "id": state,
            "dt": (base + timedelta(seconds=index)).isoformat(),
            "ts": int((base + timedelta(seconds=index)).timestamp() * 1_000_000),
            "media_type": 0,
            "thumbnail_state": state,
            "thumb_cache_key": f"thumb-{state}",
        }
        for index, state in enumerate(("ready", "pending", "failed", "stale"))
    )

    rows = store.read_collection_window(CollectionQuery(), 0, 10).rows

    assert [row["id"] for row in rows] == ["ready"]
    assert [row["id"] for row in store.read_thumbnail_backfill_candidates(
        CollectionQuery(), 0, 10
    )] == ["stale"]


def test_collection_query_excludes_recently_deleted_from_normal_views(store: IndexStore) -> None:
    base = datetime(2024, 1, 1)
    store.write_rows(
        [
            {
                "rel": "Album/keep.jpg",
                "id": "keep",
                "parent_album_path": "Album",
                "dt": base.isoformat(),
                "ts": int(base.timestamp() * 1_000_000),
                "media_type": 0,
                "thumb_cache_key": "thumb-keep",
            },
            {
                "rel": f"{RECENTLY_DELETED_DIR_NAME}/deleted.jpg",
                "id": "deleted",
                "parent_album_path": RECENTLY_DELETED_DIR_NAME,
                "dt": (base + timedelta(seconds=1)).isoformat(),
                "ts": int((base + timedelta(seconds=1)).timestamp() * 1_000_000),
                "media_type": 0,
                "thumb_cache_key": "thumb-deleted",
            },
        ]
    )

    all_photos = CollectionQuery(collection_type=CollectionType.ALL_PHOTOS)
    assert [row["id"] for row in store.read_collection_window(all_photos, 0, 10).rows] == [
        "keep"
    ]

    trash = CollectionQuery(
        collection_type=CollectionType.ALBUM,
        album_path=RECENTLY_DELETED_DIR_NAME,
    )
    assert [row["id"] for row in store.read_collection_window(trash, 0, 10).rows] == [
        "deleted"
    ]


def test_collection_page_uses_sort_ts_keyset_cursor(store: IndexStore) -> None:
    base = datetime(2024, 1, 1)
    store.write_rows(
        {
            "rel": f"photo-{index}.jpg",
            "id": f"asset-{index}",
            "dt": (base + timedelta(seconds=index)).isoformat(),
            "ts": int((base + timedelta(seconds=index)).timestamp() * 1_000_000),
            "media_type": 0,
            "thumb_cache_key": f"thumb-{index}",
        }
        for index in range(5)
    )

    query = CollectionQuery(collection_type=CollectionType.ALL_PHOTOS)
    first = store.read_collection_page(query, limit=2)
    assert [row["id"] for row in first.rows] == ["asset-4", "asset-3"]
    assert first.next_cursor == PageCursor(
        sort_ts=first.rows[-1]["sort_ts"],
        asset_id="asset-3",
        asset_rel="photo-3.jpg",
    )

    second = store.read_collection_page(query, cursor=first.next_cursor, limit=2)
    assert [row["id"] for row in second.rows] == ["asset-2", "asset-1"]


def test_collection_page_uses_active_sort_key_cursor(store: IndexStore) -> None:
    base = datetime(2024, 1, 1)
    store.write_rows(
        {
            "rel": f"{name}.jpg",
            "id": name,
            "dt": (base + timedelta(seconds=index)).isoformat(),
            "ts": int((base + timedelta(seconds=index)).timestamp() * 1_000_000),
            "media_type": 0,
            "thumb_cache_key": f"thumb-{name}",
        }
        for index, name in enumerate(("a", "b", "c", "d"))
    )

    query = CollectionQuery(
        collection_type=CollectionType.ALL_PHOTOS,
        sort_key="rel",
        sort_direction=SortDirection.ASC,
    )
    first = store.read_collection_page(query, limit=2)
    assert [row["id"] for row in first.rows] == ["a", "b"]
    assert first.next_cursor == PageCursor(
        sort_ts=first.rows[-1]["sort_ts"],
        asset_id="b",
        sort_value="b.jpg",
        asset_rel="b.jpg",
    )

    second = store.read_collection_page(query, cursor=first.next_cursor, limit=2)
    assert [row["id"] for row in second.rows] == ["c", "d"]


def test_collection_page_keeps_duplicate_content_ids(store: IndexStore) -> None:
    store.write_rows(
        {
            "rel": f"duplicate-{index}.jpg",
            "id": "same-content-id",
            "dt": "2024-01-01T00:00:00",
            "ts": 1_704_067_200_000_000,
            "media_type": 0,
            "thumb_cache_key": f"thumb-{index}",
        }
        for index in range(4)
    )

    query = CollectionQuery(collection_type=CollectionType.ALL_PHOTOS)
    first = store.read_collection_page(query, limit=2)
    second = store.read_collection_page(query, cursor=first.next_cursor, limit=2)

    assert [row["rel"] for row in first.rows + second.rows] == [
        "duplicate-3.jpg",
        "duplicate-2.jpg",
        "duplicate-1.jpg",
        "duplicate-0.jpg",
    ]


@pytest.mark.parametrize("deleted_first", [False, True])
def test_asset_id_lookup_prefers_active_copy_without_hiding_deleted_assets(
    store: IndexStore, deleted_first: bool
) -> None:
    copies = [
        {"id": "shared", "rel": "Album/active.jpg"},
        {"id": "shared", "rel": f"{RECENTLY_DELETED_DIR_NAME}/copy.jpg", "is_deleted": 1},
    ]
    if deleted_first:
        copies.reverse()
    deleted_rel = f"{RECENTLY_DELETED_DIR_NAME}/only-deleted.jpg"
    store.write_rows([*copies, {"id": "deleted", "rel": deleted_rel, "is_deleted": 1}])

    rows = store.get_rows_by_ids(["shared", "deleted", "missing"])

    assert set(rows) == {"shared", "deleted"}
    assert rows["shared"]["rel"] == "Album/active.jpg"
    assert rows["shared"]["is_deleted"] == 0
    assert rows["deleted"]["rel"] == deleted_rel
    assert rows["deleted"]["is_deleted"] == 1
    assert store.get_rows_by_rels([copies[0]["rel"], copies[1]["rel"]]).keys() == {
        copy["rel"] for copy in copies
    }


def test_find_row_by_path_uses_collection_lookup(store: IndexStore, tmp_path: Path) -> None:
    library_root = store.library_root
    base = datetime(2024, 1, 1)
    store.write_rows(
        {
            "rel": f"Album/photo-{index}.jpg",
            "id": f"asset-{index}",
            "dt": (base + timedelta(seconds=index)).isoformat(),
            "ts": int((base + timedelta(seconds=index)).timestamp() * 1_000_000),
            "parent_album_path": "Album",
            "media_type": 0,
            "thumb_cache_key": f"thumb-{index}",
        }
        for index in range(4)
    )

    query = CollectionQuery(collection_type=CollectionType.ALBUM, album_path="Album")

    assert store.find_row_by_path(query, library_root / "Album" / "photo-3.jpg") == 0
    assert store.find_row_by_path(query, library_root / "Album" / "photo-1.jpg") == 2
    assert store.find_row_by_path(query, tmp_path / "outside.jpg") is None


def test_asset_availability_notifications_follow_commits_and_skip_thumbnail_updates(
    store: IndexStore,
) -> None:
    observed = []
    store.subscribe_asset_changes(
        lambda: observed.append(tuple(store.get_rows_by_ids(["a"]).values()))
    )
    store.append_rows([{"id": "a", "rel": "Album/a.jpg"}])
    assert len(observed) == 1
    assert observed[0][0]["rel"] == "Album/a.jpg"
    with pytest.raises(RuntimeError):
        with store.transaction():
            store.remove_rows(["Album/a.jpg"])
            raise RuntimeError("rollback")
    assert len(observed) == 1
    with store.transaction() as conn:
        conn.execute("UPDATE assets SET thumb_updated_at = 123 WHERE id = 'a'")
    assert len(observed) == 1
    with store.defer_asset_notifications():
        store.remove_rows(["Album/a.jpg"])
        assert len(observed) == 1
        store.append_rows([{"id": "a", "rel": "Moved/a.jpg"}])
        assert len(observed) == 1
    assert len(observed) == 2
    assert observed[-1][0]["rel"] == "Moved/a.jpg"


def test_recognition_membership_queries_do_not_load_thumbnail_payloads(store, monkeypatch) -> None:
    store.write_rows(
        [
            {"id": "active", "rel": "Album/a.jpg", "micro_thumbnail": b"thumbnail-payload"},
            {"id": "deleted", "rel": f"{RECENTLY_DELETED_DIR_NAME}/b.jpg", "is_deleted": 1},
        ]
    )
    monkeypatch.setattr(
        store, "_db_row_to_dict", lambda _row: pytest.fail("full asset mapping is unnecessary")
    )
    ids = [*(f"missing-{index}" for index in range(1000)), "active", "deleted"]
    assert store.get_active_asset_ids(ids) == {"active"}
    paths = store.get_all_rows_by_ids(ids)
    assert {row["id"] for row in paths} == {"active", "deleted"}
    assert all("micro_thumbnail" not in row for row in paths)


def test_asset_observers_survive_repository_reopen_and_remain_library_scoped(tmp_path) -> None:
    first = IndexStore(tmp_path / "First")
    second = IndexStore(tmp_path / "Second")
    events = []
    first.subscribe_asset_changes(lambda: events.append("first"))
    second.append_rows([{"id": "b", "rel": "b.jpg"}])
    assert events == []
    reopened = IndexStore(tmp_path / "First")
    reopened.append_rows([{"id": "a", "rel": "a.jpg"}])
    assert events == ["first"]
    first.mark_asset_availability_uncertain()
    assert reopened.asset_availability_uncertain
    reopened.confirm_asset_availability()
    assert not first.asset_availability_uncertain


def test_find_row_by_path_distinguishes_duplicate_content_ids(store: IndexStore) -> None:
    library_root = store.library_root
    store.write_rows(
        {
            "rel": f"Album/duplicate-{index}.jpg",
            "id": "same-content-id",
            "dt": "2024-01-01T00:00:00",
            "ts": 1_704_067_200_000_000,
            "parent_album_path": "Album",
            "media_type": 0,
            "thumb_cache_key": f"thumb-{index}",
        }
        for index in range(3)
    )

    query = CollectionQuery(collection_type=CollectionType.ALBUM, album_path="Album")

    assert store.find_row_by_path(query, library_root / "Album/duplicate-2.jpg") == 0
    assert store.find_row_by_path(query, library_root / "Album/duplicate-1.jpg") == 1
    assert store.find_row_by_path(query, library_root / "Album/duplicate-0.jpg") == 2


def test_find_row_by_path_uses_active_sort_key(store: IndexStore) -> None:
    library_root = store.library_root
    base = datetime(2024, 1, 1)
    store.write_rows(
        {
            "rel": f"Album/{name}.jpg",
            "id": name,
            "dt": (base + timedelta(seconds=index)).isoformat(),
            "ts": int((base + timedelta(seconds=index)).timestamp() * 1_000_000),
            "parent_album_path": "Album",
            "media_type": 0,
            "thumb_cache_key": f"thumb-{name}",
        }
        for index, name in enumerate(("c", "a", "b"))
    )

    query = CollectionQuery(
        collection_type=CollectionType.ALBUM,
        album_path="Album",
        sort_key="rel",
        sort_direction=SortDirection.ASC,
    )

    assert store.find_row_by_path(query, library_root / "Album" / "a.jpg") == 0
    assert store.find_row_by_path(query, library_root / "Album" / "b.jpg") == 1
    assert store.find_row_by_path(query, library_root / "Album" / "c.jpg") == 2


def test_collection_window_uses_anchor_seek_for_deep_offsets(
    store: IndexStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    base = datetime(2024, 1, 1)
    store.write_rows(
        {
            "rel": f"photo-{index:05d}.jpg",
            "id": "same-content-id",
            "dt": base.isoformat(),
            "ts": int(base.timestamp() * 1_000_000),
            "media_type": 0,
            "thumb_cache_key": f"thumb-{index}",
        }
        for index in range(10_000)
    )

    offsets: list[int] = []
    original_build_collection_query = QueryBuilder.build_collection_query

    def recording_build_collection_query(*args, **kwargs):
        offsets.append(int(kwargs.get("offset", 0) or 0))
        return original_build_collection_query(*args, **kwargs)

    monkeypatch.setattr(
        QueryBuilder,
        "build_collection_query",
        staticmethod(recording_build_collection_query),
    )

    query = CollectionQuery(collection_type=CollectionType.ALL_PHOTOS)
    window = store.read_collection_window(query, first=7_000, limit=120)

    assert window.first == 7_000
    assert len(window.rows) == 120
    assert window.rows[0]["rel"] == "photo-02999.jpg"
    assert window.rows[-1]["rel"] == "photo-02880.jpg"
    assert all(offset == 0 for offset in offsets)


def test_album_collection_deep_window_filters_live_and_other_album_rows(store: IndexStore) -> None:
    base = datetime(2024, 1, 1)
    visible_rows = [
        {
            "rel": f"Album/photo-{index:05d}.jpg",
            "id": f"asset-{index:05d}",
            "parent_album_path": "Album",
            "dt": (base + timedelta(seconds=index)).isoformat(),
            "ts": int((base + timedelta(seconds=index)).timestamp() * 1_000_000),
            "media_type": 0,
            "thumb_cache_key": f"thumb-{index}",
        }
        for index in range(10_000)
    ]
    hidden_rows = [
        {
            "rel": "Album/pending.jpg",
            "id": "pending",
            "parent_album_path": "Album",
            "dt": (base + timedelta(days=1)).isoformat(),
            "ts": int((base + timedelta(days=1)).timestamp() * 1_000_000),
            "media_type": 0,
            "thumbnail_state": "pending",
        },
        {
            "rel": "Album/motion.mov",
            "id": "motion",
            "parent_album_path": "Album",
            "dt": (base + timedelta(days=2)).isoformat(),
            "ts": int((base + timedelta(days=2)).timestamp() * 1_000_000),
            "media_type": 1,
            "live_role": 1,
        },
        {
            "rel": "Other/photo.jpg",
            "id": "other",
            "parent_album_path": "Other",
            "dt": (base + timedelta(days=3)).isoformat(),
            "ts": int((base + timedelta(days=3)).timestamp() * 1_000_000),
            "media_type": 0,
            "thumb_cache_key": "thumb-other",
        },
    ]
    store.write_rows([*visible_rows, *hidden_rows])

    query = CollectionQuery(collection_type=CollectionType.ALBUM, album_path="Album")
    window = store.read_collection_window(query, first=7_000, limit=3)

    assert [row["id"] for row in window.rows] == [
        "asset-02999",
        "asset-02998",
        "asset-02997",
    ]


def test_sync_favorites_non_ascii(store: IndexStore) -> None:
    """Test synchronizing favorites with non-ASCII filenames."""
    rows = [
        {"rel": "café.jpg", "is_favorite": 0},
        {"rel": "文件.jpg", "is_favorite": 0},
        {"rel": "фото.jpg", "is_favorite": 1},
    ]
    store.write_rows(rows)

    # Sync: café=Fav, 文件=Fav, фото=NotFav
    store.sync_favorites(["café.jpg", "文件.jpg"])

    data = {r["rel"]: r["is_favorite"] for r in store.read_all()}
    assert data["café.jpg"] == 1
    assert data["文件.jpg"] == 1
    assert data["фото.jpg"] == 0

def test_sync_favorites_unicode_normalization(store: IndexStore) -> None:
    """Test synchronizing favorites with different Unicode normalization forms."""
    import unicodedata
    
    # Use NFD form (decomposed) in the database
    cafe_nfd = unicodedata.normalize("NFD", "café")  # e + combining acute accent
    rows = [
        {"rel": cafe_nfd, "is_favorite": 0},
        {"rel": "normal.jpg", "is_favorite": 0},
    ]
    store.write_rows(rows)

    # Use NFC form (composed) in the input
    cafe_nfc = unicodedata.normalize("NFC", "café")  # é as single character
    
    # These should match even though they're different byte sequences
    assert cafe_nfc != cafe_nfd
    assert unicodedata.normalize("NFC", cafe_nfc) == unicodedata.normalize("NFC", cafe_nfd)
    
    store.sync_favorites([cafe_nfc])

    # The database should have updated the row with the NFD key
    data = {r["rel"]: r["is_favorite"] for r in store.read_all()}
    assert data[cafe_nfd] == 1
    assert data["normal.jpg"] == 0

def test_sync_favorites_mixed_unicode_forms(store: IndexStore) -> None:
    """Test syncing when database and input use different Unicode forms."""
    import unicodedata
    
    # Store paths in different normalization forms
    rows = [
        {"rel": unicodedata.normalize("NFC", "café.jpg"), "is_favorite": 0},
        {"rel": unicodedata.normalize("NFD", "naïve.jpg"), "is_favorite": 1},
        {"rel": "regular.jpg", "is_favorite": 0},
    ]
    store.write_rows(rows)
    
    # Input uses opposite normalization forms
    input_list = [
        unicodedata.normalize("NFD", "café.jpg"),  # NFD form
        unicodedata.normalize("NFC", "naïve.jpg"),  # NFC form
    ]
    
    store.sync_favorites(input_list)
    
    # Both should be marked as favorites despite different normalization
    data = {r["rel"]: r["is_favorite"] for r in store.read_all()}
    assert data[unicodedata.normalize("NFC", "café.jpg")] == 1
    assert data[unicodedata.normalize("NFD", "naïve.jpg")] == 1
    assert data["regular.jpg"] == 0


def test_collection_window_reuses_count_until_order_changes(store: IndexStore) -> None:
    store.write_rows(
        [
                {
                    "rel": "ready.jpg",
                    "id": "ready",
                    "thumbnail_state": "ready",
                    "micro_thumbnail": b"thumb",
                    "thumb_cache_key": "thumb-ready",
                }
            ]
        )
    query = CollectionQuery()

    with patch.object(store, "count_collection", wraps=store.count_collection) as count:
        first = store.read_collection_window(query, 0, 10)
        store.update_thumbnail_ready(
            "ready.jpg", micro_thumbnail=b"new-thumb", thumb_cache_key="thumb-ready",
        )
        second = store.read_collection_window(query, 0, 10)
        assert first.total_count == second.total_count == 1
        assert first.order_revision == second.order_revision
        assert first.collection_revision < second.collection_revision
        assert second.rows[0]["micro_thumbnail"] == b"new-thumb"
        count.assert_called_once_with(query)

        store.remove_rows(["ready.jpg"])
        empty = store.read_collection_window(query, 0, 10)
        assert empty.total_count == 0
        assert empty.order_revision > second.order_revision
        assert empty.collection_revision > second.collection_revision
        assert count.call_count == 2


def test_old_window_cannot_republish_a_count_after_another_writer_commits(store: IndexStore) -> None:
    query = CollectionQuery()

    def ready_row(number: int) -> dict:
        return {
            "rel": f"{number:03}.jpg", "id": str(number), "sort_ts": number,
            "thumbnail_state": "ready", "thumb_cache_key": f"key-{number}",
        }

    store.merge_scan_rows([ready_row(0)])
    separate_writer = IndexStore(store.library_root)
    count_read = Event()
    finish_read = Event()
    count_collection = store.count_collection

    def pause_first_count(query: CollectionQuery) -> int:
        count = count_collection(query)
        if not count_read.is_set():
            count_read.set()
            assert finish_read.wait(5)
        return count

    with ThreadPoolExecutor(max_workers=1) as workers, patch.object(
        store, "count_collection", side_effect=pause_first_count,
    ):
        old_window = workers.submit(store.read_gallery_collection_window, query, 0, 301)
        try:
            assert count_read.wait(5)
            for start in (1, 101, 201):
                separate_writer.merge_scan_rows(ready_row(i) for i in range(start, start + 100))
            current = store.read_gallery_collection_window(query, 0, 301)
            assert current.total_count == len(current.rows) == 301
        finally:
            finish_read.set()
        old = old_window.result(timeout=5)
        assert old.total_count == len(old.rows) == 1
        assert old.collection_revision < current.collection_revision
        newest = store.read_gallery_collection_window(query, 0, 301)
        assert newest == current
        assert [row["rel"] for row in newest.rows] == [f"{i:03}.jpg" for i in reversed(range(301))]


def test_collection_revisions_follow_upserts_relocations_and_rollback(store: IndexStore) -> None:
    query = CollectionQuery()
    row = {
        "rel": unicodedata.normalize("NFD", "album/café.jpg"), "id": "a", "sort_ts": 1, "is_favorite": 1,
        "thumbnail_state": "ready", "thumb_cache_key": "key-a", "micro_thumbnail": b"original",
    }
    store.append_rows([row])
    first = store.read_collection_window(query, 0, 5)
    store.append_rows([{**row, "micro_thumbnail": b"refresh", "thumb_cache_key": "replacement"}])
    replacement = store.read_collection_window(query, 0, 5)
    assert replacement.collection_revision > first.collection_revision
    assert replacement.order_revision == first.order_revision
    assert replacement.rows[0]["micro_thumbnail"] == b"refresh"
    asset_path = store.library_root / row["rel"]
    assert store.find_collection_positions(query, (asset_path,), replacement.order_revision) == {asset_path: ("a", 0)}
    indexed = store.get_rows_by_rels([row["rel"]])[row["rel"]]
    store.merge_scan_rows([{**indexed, "sort_ts": 3}])
    resorted = store.read_collection_window(query, 0, 5)
    assert resorted.order_revision > replacement.order_revision
    assert resorted.rows[0]["index_revision"] == indexed["index_revision"]

    with pytest.raises(RuntimeError, match="rollback"):
        with store.transaction(begin_mode="IMMEDIATE"):
            store.append_rows([{**row, "rel": "album/b.jpg", "id": "b", "sort_ts": 4}])
            uncommitted = store.read_collection_window(query, 0, 5)
            assert uncommitted.total_count == len(uncommitted.rows) == 2
            assert uncommitted.order_revision > resorted.order_revision
            raise RuntimeError("rollback")
    assert store.read_collection_window(query, 0, 5) == resorted

    store.relocate_rows({row["rel"]: "other/a.jpg"}, expected_asset_ids={row["rel"]: "a"})
    relocated = store.read_collection_window(query, 0, 5)
    assert relocated.order_revision > resorted.order_revision
    assert relocated.total_count == len(relocated.rows) == 0
    assert store.find_collection_positions(query, (asset_path,), resorted.order_revision) is None
    assert store.get_rows_by_rels(["other/a.jpg"])["other/a.jpg"]["is_favorite"] == 1


@pytest.mark.parametrize("direction", list(SortDirection))
def test_small_collection_position_lookup_counts_only_indexed_prefixes(
    store: IndexStore, direction: SortDirection,
) -> None:
    query = CollectionQuery(collection_type=CollectionType.FAVORITES, sort_direction=direction)
    with store.transaction() as conn:
        conn.execute("""
            WITH RECURSIVE numbers(n) AS (VALUES (1) UNION ALL SELECT n + 1 FROM numbers WHERE n < 20000)
            INSERT INTO assets (rel, id, sort_ts, is_favorite, thumbnail_state, thumb_cache_key)
            SELECT printf('%05d.jpg', n), 'shared-id', n / 2, 1, 'ready', 'key' FROM numbers
        """)
    store.append_rows([
        {"rel": "legacy-a.jpg", "is_favorite": 1, "thumbnail_state": "ready", "thumb_cache_key": "key"},
        {"rel": "legacy-b.jpg", "is_favorite": 1, "thumbnail_state": "ready", "thumb_cache_key": "key"},
        {"rel": "non-favorite.jpg", "thumbnail_state": "ready", "thumb_cache_key": "key"},
    ])
    window = store.read_gallery_collection_window(query, 0, 68)
    expected = {
        path: (str(row["id"] or path), rank)
        for rank, row in enumerate(window.rows)
        if rank < 2 or rank % 3 == 1
        for path in (store.library_root / row["rel"],)
    }
    paths = (*expected, store.library_root / "non-favorite.jpg", store.library_root / "missing.jpg")
    samples = 0

    def sample_instructions() -> int:
        nonlocal samples
        samples += 1
        return 0

    with store.transaction() as conn:
        conn.set_progress_handler(sample_instructions, 1000)
        try:
            assert store.find_collection_positions(query, paths, window.order_revision) == expected
        finally:
            conn.set_progress_handler(None, 0)
    assert samples < 10


def test_large_collection_position_lookup_ranks_once_across_path_chunks(store: IndexStore) -> None:
    rows = [
        {"rel": f"{i:04}.jpg", "id": f"asset-{i}", "sort_ts": i, "thumbnail_state": "ready", "thumb_cache_key": "key"}
        for i in range(1050)
    ]
    store.write_rows(rows)
    query = CollectionQuery()
    window = store.read_gallery_collection_window(query, 0, 1)
    paths = tuple(store.library_root / row["rel"] for row in rows if row["sort_ts"] != 1)
    statements = []
    with store.transaction() as conn:
        conn.set_trace_callback(statements.append)
        try:
            positions = store.find_collection_positions(query, paths, window.order_revision)
        finally:
            conn.set_trace_callback(None)

    expected = {
        store.library_root / row["rel"]: (row["id"], rank)
        for rank, row in enumerate(reversed(rows)) if row["sort_ts"] != 1
    }
    assert positions == expected
    assert sum("ROW_NUMBER()" in statement for statement in statements) == 1


def test_gallery_collection_window_uses_light_projection_with_micro(store: IndexStore) -> None:
    store.write_rows(
        [
            {
                "rel": "ready.jpg",
                "id": "ready",
                "thumbnail_state": "ready",
                "micro_thumbnail": b"thumb",
                "thumb_cache_key": "thumb-ready",
                "video_rotation_cw": 90,
                "video_linux_180_hint": True,
                "source_mtime_ns": 123456789,
                "image_orientation": 6,
                "metadata": {"camera": "wide-column"},
            }
        ]
    )

    rows = store.read_gallery_collection_window(CollectionQuery(), 0, 10).rows

    assert len(rows) == 1
    assert rows[0]["micro_thumbnail"] == b"thumb"
    assert rows[0]["video_rotation_cw"] == 90
    assert rows[0]["video_linux_180_hint"] == 1
    assert rows[0]["source_mtime_ns"] == 123456789
    assert rows[0]["image_orientation"] == 6
    assert "metadata" not in rows[0]


def test_thumbnail_hint_window_omits_micro_and_does_not_count(store: IndexStore) -> None:
    store.write_rows(
        [
            {
                "rel": "ready.jpg",
                "id": "ready",
                "thumbnail_state": "ready",
                "micro_thumbnail": b"thumb",
                "thumb_cache_key": "thumb-ready",
            }
        ]
    )

    with patch.object(
        store,
        "count_collection",
        side_effect=AssertionError("hint reads must not count"),
    ):
        window = store.read_thumbnail_hint_window(CollectionQuery(), 0, 10)

    assert window.total_count == -1
    assert window.rows == [
        {
            "rel": "ready.jpg",
            "thumb_cache_key": "thumb-ready",
            "thumbnail_state": "ready",
            "thumb_revision": None,
        }
    ]


def test_thumbnail_backfill_candidates_and_ready_update(store: IndexStore) -> None:
    store.write_rows(
        [
            {
                "rel": "stale.jpg",
                "id": "stale",
                "thumbnail_state": "stale",
            }
        ]
    )
    query = CollectionQuery()

    candidates = store.read_thumbnail_backfill_candidates(query, 0, 10)
    assert [row["rel"] for row in candidates] == ["stale.jpg"]

    store.update_thumbnail_ready(
        "stale.jpg",
        micro_thumbnail=b"thumb",
        thumb_cache_key="thumb-stale",
    )
    rows = store.read_collection_window(query, 0, 10).rows
    assert [row["rel"] for row in rows] == ["stale.jpg"]
    assert rows[0]["thumbnail_state"] == "ready"


def test_thumbnail_revision_cas_rejects_old_publish_and_noop_updates(
    store: IndexStore,
) -> None:
    store.write_rows(
        [
            {
                "rel": "edited.jpg",
                "id": "edited",
                "thumbnail_state": "ready",
                "micro_thumbnail": b"old-micro",
                "thumb_cache_key": "stable-key",
                "thumb_revision": "revision-1",
                "index_revision": 4,
            }
        ]
    )

    assert store.mark_thumbnail_stale(
        "edited.jpg", desired_revision="revision-2"
    )
    stale = store.get_rows_by_rels(["edited.jpg"])["edited.jpg"]
    assert stale["thumbnail_state"] == "stale"
    assert stale["micro_thumbnail"] is None
    stale_index_revision = stale["index_revision"]

    assert not store.update_thumbnail_ready(
        "edited.jpg",
        micro_thumbnail=b"old-result",
        thumb_cache_key="stable-key",
        expected_revision="revision-1",
    )
    rejected = store.get_rows_by_rels(["edited.jpg"])["edited.jpg"]
    assert rejected["thumbnail_state"] == "stale"
    assert rejected["index_revision"] == stale_index_revision

    assert store.update_thumbnail_ready(
        "edited.jpg",
        micro_thumbnail=b"new-result",
        thumb_cache_key="stable-key",
        expected_revision="revision-2",
    )
    ready = store.get_rows_by_rels(["edited.jpg"])["edited.jpg"]
    assert ready["thumbnail_state"] == "ready"
    assert ready["micro_thumbnail"] == b"new-result"
    ready_index_revision = ready["index_revision"]

    assert not store.update_thumbnail_ready(
        "edited.jpg",
        micro_thumbnail=b"new-result",
        thumb_cache_key="stable-key",
        expected_revision="revision-2",
    )
    unchanged_ready = store.get_rows_by_rels(["edited.jpg"])["edited.jpg"]
    assert unchanged_ready["index_revision"] == ready_index_revision

    assert store.mark_thumbnail_stale(
        "edited.jpg", desired_revision="revision-2"
    )
    stale_again = store.get_rows_by_rels(["edited.jpg"])["edited.jpg"]
    assert not store.mark_thumbnail_stale(
        "edited.jpg", desired_revision="revision-2"
    )
    unchanged_stale = store.get_rows_by_rels(["edited.jpg"])["edited.jpg"]
    assert unchanged_stale["index_revision"] == stale_again["index_revision"]


def test_scan_merge_preserves_newer_stale_thumbnail_revision(store: IndexStore) -> None:
    store.write_rows(
        [
            {
                "rel": "edited.jpg",
                "id": "edited",
                "thumbnail_state": "stale",
                "micro_thumbnail": None,
                "thumb_cache_key": "stable-key",
                "thumb_revision": "revision-2",
            }
        ]
    )

    merged = store.merge_scan_rows(
        [
            {
                "rel": "edited.jpg",
                "id": "edited",
                "thumbnail_state": "ready",
                "micro_thumbnail": b"old-result",
                "thumb_cache_key": "stable-key",
                "thumb_revision": "revision-1",
            }
        ]
    )

    assert merged[0]["thumbnail_state"] == "stale"
    assert merged[0]["micro_thumbnail"] is None
    assert merged[0]["thumb_revision"] == "revision-2"
    persisted = store.get_rows_by_rels(["edited.jpg"])["edited.jpg"]
    assert persisted["thumbnail_state"] == "stale"
    assert persisted["thumb_revision"] == "revision-2"


def test_late_scan_keeps_ready_thumbnail_for_committed_edit(store: IndexStore) -> None:
    source = store.library_root / "photo.jpg"
    source.write_bytes(b"source")
    old_scan = {
        "rel": source.name,
        "thumbnail_state": "ready",
        "thumb_cache_key": "stable-key",
        "thumb_revision": thumbnail_revision(source),
        "micro_thumbnail": b"original",
    }
    store.write_rows([old_scan])

    source.with_suffix(".ipo").write_bytes(b"edited")
    edit_revision = thumbnail_revision(source)
    assert store.mark_thumbnail_stale(source.name, desired_revision=edit_revision)
    assert store.update_thumbnail_ready(
        source.name,
        expected_revision=edit_revision,
        thumb_cache_key="stable-key",
        micro_thumbnail=b"edited",
    )

    [merged] = store.merge_scan_rows([old_scan])
    assert merged["thumb_revision"] == edit_revision
    assert merged["micro_thumbnail"] == b"edited"


def test_late_failed_scan_cannot_replace_success_for_same_revision(store: IndexStore) -> None:
    store.append_rows([{
        "rel": "photo.jpg", "id": "photo", "ts": 1, "thumbnail_state": "stale",
        "thumb_revision": "edit-revision",
    }])
    scanned = store.get_rows_by_rels(["photo.jpg"])["photo.jpg"]
    scanned.update(thumbnail_state="failed", thumb_error="temporarily unreadable")
    assert store.update_thumbnail_ready(
        "photo.jpg", expected_revision="edit-revision", thumb_cache_key="valid-key",
        micro_thumbnail=b"edited",
    )

    store.merge_scan_rows([scanned])

    row = store.get_rows_by_rels(["photo.jpg"])["photo.jpg"]
    assert row["thumbnail_state"] == "ready"
    assert row["micro_thumbnail"] == b"edited"
    assert row["thumb_error"] is None


def test_scan_accepts_replaced_source_while_edit_thumbnail_is_stale(store: IndexStore) -> None:
    source = store.library_root / "photo.jpg"
    source.write_bytes(b"source")
    original_revision = thumbnail_revision(source)
    store.write_rows([{
        "rel": source.name,
        "thumbnail_state": "stale",
        "thumb_cache_key": "stable-key",
        "thumb_revision": original_revision,
    }])

    source.write_bytes(b"replacement source")
    replacement_revision = thumbnail_revision(source)
    [merged] = store.merge_scan_rows([{
        "rel": source.name,
        "thumbnail_state": "ready",
        "thumb_cache_key": "stable-key",
        "thumb_revision": replacement_revision,
        "micro_thumbnail": b"replacement thumbnail",
    }])

    assert replacement_revision != original_revision
    assert merged["thumb_revision"] == replacement_revision
    assert merged["thumbnail_state"] == "ready"


def test_scan_marks_thumbnail_stale_when_neither_revision_is_current(store: IndexStore) -> None:
    source = store.library_root / "photo.jpg"
    source.write_bytes(b"first source")
    previous = {
        "rel": source.name,
        "thumbnail_state": "ready",
        "thumb_cache_key": "stable-key",
        "thumb_revision": thumbnail_revision(source),
        "micro_thumbnail": b"first thumbnail",
    }
    store.write_rows([previous])
    source.write_bytes(b"second longer source")
    incoming = {
        **previous,
        "thumb_revision": thumbnail_revision(source),
        "micro_thumbnail": b"second thumbnail",
    }
    source.write_bytes(b"third and even longer source")

    [merged] = store.merge_scan_rows([incoming])

    assert merged["thumbnail_state"] == "stale"
    assert merged["thumb_revision"] == thumbnail_revision(source)
    assert merged["thumb_cache_key"] == "stable-key"
    assert merged["micro_thumbnail"] is None


def test_scan_revalidates_after_an_edit_commits_during_revision_read(
    store: IndexStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = store.library_root / "photo.jpg"
    source.write_bytes(b"original")
    previous = {
        "rel": source.name,
        "thumbnail_state": "ready",
        "thumb_cache_key": "stable-key",
        "thumb_revision": thumbnail_revision(source),
    }
    store.write_rows([previous])
    source.write_bytes(b"replacement")
    incoming = {**previous, "thumb_revision": thumbnail_revision(source)}
    sampled = Event()
    resume = Event()
    read_revision = store._current_thumbnail_revision

    def interleaved_revision(rel: str) -> str | None:
        revision = read_revision(rel)
        if not sampled.is_set():
            sampled.set()
            assert resume.wait(5)
        return revision

    monkeypatch.setattr(store, "_current_thumbnail_revision", interleaved_revision)
    with ThreadPoolExecutor(max_workers=2) as workers:
        merge = workers.submit(store.merge_scan_rows, [incoming])
        try:
            assert sampled.wait(5)
            source.with_suffix(".ipo").write_bytes(b"new edit")
            edit_revision = thumbnail_revision(source)
            mark_edit = workers.submit(
                store.mark_thumbnail_stale, source.name, desired_revision=edit_revision
            )
            assert mark_edit.result(timeout=3)
        finally:
            resume.set()
        [merged] = merge.result(timeout=5)

    assert merged["thumbnail_state"] == "stale"
    assert merged["thumb_revision"] == edit_revision
