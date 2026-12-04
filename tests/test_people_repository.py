from __future__ import annotations

import sqlite3
from contextlib import closing
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import pytest

from iPhoto.people.pipeline import DetectedAssetFaces
from iPhoto.people.repository import (
    FaceRecord,
    FaceRepository,
    FaceStateRepository,
    ManualFaceRecord,
    PersonRecord,
)
from iPhoto.people.scan_session import FaceScanSession


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _face_record(
    *,
    face_id: str,
    asset_id: str,
    asset_rel: str,
    person_id: str | None,
    thumbnail_path: str | None = None,
    embedding: np.ndarray | None = None,
    face_key: str | None = None,
) -> FaceRecord:
    if embedding is None:
        embedding = np.asarray([1.0, 0.0, 0.0], dtype=np.float32)
    return FaceRecord(
        face_id=face_id,
        face_key=face_key or f"key-{face_id}",
        asset_id=asset_id,
        asset_rel=asset_rel,
        box_x=10,
        box_y=12,
        box_w=80,
        box_h=80,
        confidence=0.99,
        embedding=embedding,
        embedding_dim=int(embedding.shape[0]),
        thumbnail_path=thumbnail_path,
        person_id=person_id,
        detected_at=_now_iso(),
        image_width=400,
        image_height=300,
    )


def _manual_face_record(
    *,
    face_id: str,
    asset_id: str,
    asset_rel: str,
    person_id: str,
    thumbnail_path: str | None = None,
) -> ManualFaceRecord:
    return ManualFaceRecord(
        face_id=face_id,
        asset_id=asset_id,
        asset_rel=asset_rel,
        box_x=10,
        box_y=12,
        box_w=80,
        box_h=80,
        thumbnail_path=thumbnail_path,
        person_id=person_id,
        created_at=_now_iso(),
        image_width=400,
        image_height=300,
    )


def _person_record(
    *,
    person_id: str,
    key_face_id: str,
    face_count: int,
    name: str | None = "Alice",
    embedding: np.ndarray | None = None,
) -> PersonRecord:
    if embedding is None:
        embedding = np.asarray([1.0, 0.0, 0.0], dtype=np.float32)
    timestamp = _now_iso()
    sample_count = int(face_count)
    return PersonRecord(
        person_id=person_id,
        name=name,
        key_face_id=key_face_id,
        face_count=face_count,
        center_embedding=embedding,
        created_at=timestamp,
        updated_at=timestamp,
        sample_count=sample_count,
        profile_state="stable" if sample_count >= 3 else "unstable",
    )


def test_person_summaries_read_while_writer_holds_reserved_lock(tmp_path: Path) -> None:
    repository = FaceRepository(tmp_path / "face_index.db")
    repository.initialize()
    locker = sqlite3.connect(repository.db_path, timeout=0.1)
    try:
        locker.execute("BEGIN IMMEDIATE")

        assert repository.get_person_summaries() == []
    finally:
        locker.rollback()
        locker.close()


def test_person_summary_asset_count_counts_unique_auto_and_manual_assets(
    tmp_path: Path,
) -> None:
    repository = FaceRepository(tmp_path / "face_index.db", tmp_path / "face_state.db")
    face_a = _face_record(
        face_id="face-a",
        asset_id="asset-a",
        asset_rel="album/a.jpg",
        person_id="person-a",
    )
    face_b = _face_record(
        face_id="face-b",
        asset_id="asset-a",
        asset_rel="album/a.jpg",
        person_id="person-a",
    )
    person = _person_record(
        person_id="person-a",
        key_face_id="face-a",
        face_count=2,
        name="Alice",
    )
    repository.replace_all([face_a, face_b], [person])
    assert repository.state_repository is not None
    repository.state_repository.add_manual_face(
        ManualFaceRecord(
            face_id="manual-a",
            asset_id="asset-a",
            asset_rel="album/a.jpg",
            box_x=20,
            box_y=20,
            box_w=80,
            box_h=80,
            thumbnail_path=None,
            person_id="person-a",
            created_at=_now_iso(),
            image_width=400,
            image_height=300,
        )
    )

    summaries = repository.get_person_summaries()

    assert summaries[0].face_count == 3
    assert summaries[0].asset_count == 1


def test_group_members_legacy_schema_migrates_to_identity_members(tmp_path: Path) -> None:
    db_path = tmp_path / "face_state.db"
    timestamp = _now_iso()
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            """
            CREATE TABLE people_groups (
                group_id TEXT PRIMARY KEY,
                member_key TEXT NOT NULL UNIQUE,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE people_group_members (
                group_id TEXT NOT NULL,
                person_id TEXT NOT NULL,
                position INTEGER NOT NULL,
                PRIMARY KEY (group_id, person_id)
            )
            """
        )
        conn.execute(
            "INSERT INTO people_groups VALUES (?, ?, ?, ?)",
            ("group-a", "person-a|person-b", timestamp, timestamp),
        )
        conn.executemany(
            "INSERT INTO people_group_members VALUES (?, ?, ?)",
            [
                ("group-a", "person-a", 0),
                ("group-a", "person-b", 1),
            ],
        )

    repository = FaceStateRepository(db_path)
    repository.initialize()

    [group] = repository.list_groups()
    assert group.member_person_ids == ("person-a", "person-b")
    assert [(member.kind, member.entity_id) for member in group.member_entities] == [
        ("person", "person-a"),
        ("person", "person-b"),
    ]
    duplicate = repository.create_group(("person-a", "person-b"))
    assert duplicate is not None
    assert duplicate.group_id == "group-a"
    with sqlite3.connect(db_path) as conn:
        columns = {
            str(row[1])
            for row in conn.execute("PRAGMA table_info(people_group_members)").fetchall()
        }
        [member_key] = [
            str(row[0])
            for row in conn.execute(
                "SELECT member_key FROM people_groups WHERE group_id = ?",
                ("group-a",),
            ).fetchall()
        ]
    assert {"member_kind", "member_id"}.issubset(columns)
    assert member_key == "person:person-a\x1fperson:person-b"


def test_remove_faces_for_assets_deletes_affected_person_rows_first(tmp_path: Path) -> None:
    repository = FaceRepository(tmp_path / "face_index.db")
    face_a = _face_record(
        face_id="face-a",
        asset_id="asset-a",
        asset_rel="album/a.jpg",
        person_id="person-a",
    )
    face_b = _face_record(
        face_id="face-b",
        asset_id="asset-b",
        asset_rel="album/b.jpg",
        person_id="person-a",
    )
    person = _person_record(person_id="person-a", key_face_id="face-a", face_count=2)
    repository.replace_all([face_a, face_b], [person])

    repository.remove_faces_for_assets(["asset-a"], ["album/a.jpg"])

    remaining_faces = repository.get_all_faces()
    assert [face.face_id for face in remaining_faces] == ["face-b"]
    assert repository.get_person_summaries() == []


def test_person_cover_persists_and_custom_cover_survives_rescan(tmp_path: Path) -> None:
    repository = FaceRepository(tmp_path / "face_index.db", tmp_path / "face_state.db")
    faces = [
        _face_record(
            face_id="face-default",
            asset_id="asset-default",
            asset_rel="album/default.jpg",
            person_id="person-a",
            thumbnail_path="thumbnails/default.jpg",
        ),
        _face_record(
            face_id="face-custom",
            asset_id="asset-custom",
            asset_rel="album/custom.jpg",
            person_id="person-a",
            thumbnail_path="thumbnails/custom.jpg",
        ),
    ]
    person = _person_record(
        person_id="person-a",
        key_face_id="face-default",
        face_count=2,
        name="Alice",
    )
    repository.replace_all(faces, [person])

    summaries = repository.get_person_summaries()
    assert summaries[0].thumbnail_path == (tmp_path / "thumbnails/default.jpg").resolve()
    assert repository.state_repository is not None
    assert repository.state_repository.get_person_cover_thumbnail_map(["person-a"]) == {
        "person-a": "thumbnails/default.jpg"
    }

    assert repository.set_person_cover("person-a", "face-custom") is True
    assert (
        repository.get_person_summaries()[0].thumbnail_path
        == (tmp_path / "thumbnails/custom.jpg").resolve()
    )

    repository.replace_all(faces, [person])
    assert (
        repository.get_person_summaries()[0].thumbnail_path
        == (tmp_path / "thumbnails/custom.jpg").resolve()
    )


@pytest.mark.parametrize("source", ["auto", "manual"])
def test_person_cover_candidates_preserve_order_across_sqlite_chunks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source: str
) -> None:
    repository = FaceRepository(tmp_path / "face_index.db", tmp_path / "face_state.db")
    face_ids = [f"face-{index:04d}" for index in range(905)]
    if source == "auto":
        repository.replace_all(
            [
                _face_record(
                    face_id=face_id,
                    asset_id=face_id,
                    asset_rel=f"album/{face_id}.jpg",
                    person_id="person-a",
                    thumbnail_path=f"thumbnails/{face_id}.jpg",
                )
                for face_id in face_ids
            ],
            [
                _person_record(
                    person_id="person-a", key_face_id=face_ids[-1], face_count=len(face_ids)
                )
            ],
        )
        expected_order = [face_ids[-1], *face_ids[:-1]]
    else:
        repository.replace_all([], [])
        manual_face = _manual_face_record(
            face_id="unused", asset_id="unused", asset_rel="unused.jpg", person_id="person-a"
        )
        for face_id in reversed(face_ids):
            repository.state_repository.upsert_manual_face(
                replace(
                    manual_face,
                    face_id=face_id,
                    asset_id=face_id,
                    asset_rel=f"album/{face_id}.jpg",
                    thumbnail_path=f"thumbnails/{face_id}.jpg",
                )
            )
        expected_order = face_ids

    def limit_variables(connect):
        def open_connection():
            connection = connect()
            connection.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, 900)
            return connection

        return open_connection

    for store in (repository, repository.state_repository):
        monkeypatch.setattr(store, "_connect", limit_variables(store._connect))

    candidates = repository.get_person_cover_candidates(["person-a"])["person-a"]

    assert [candidate.asset_id for candidate in candidates] == expected_order
    assert [candidate.thumbnail_path for candidate in candidates] == [
        (tmp_path / f"thumbnails/{face_id}.jpg").resolve() for face_id in expected_order
    ]
    assert [candidate.annotation_id for candidate in candidates] == expected_order
    assert all(candidate.source_kind == "person" for candidate in candidates)
    assert set(repository.get_asset_ids_by_person("person-a")) == set(expected_order)


def test_person_card_order_persists_across_reload(tmp_path: Path) -> None:
    repository = FaceRepository(tmp_path / "face_index.db", tmp_path / "face_state.db")
    faces = [
        _face_record(
            face_id="face-a",
            asset_id="asset-a",
            asset_rel="album/a.jpg",
            person_id="person-a",
        ),
        _face_record(
            face_id="face-b",
            asset_id="asset-b",
            asset_rel="album/b.jpg",
            person_id="person-b",
        ),
    ]
    persons = [
        _person_record(person_id="person-a", key_face_id="face-a", face_count=1, name="Alice"),
        _person_record(person_id="person-b", key_face_id="face-b", face_count=1, name="Bob"),
    ]
    repository.replace_all(faces, persons)

    repository.set_person_order(["person-b", "person-a"])

    ordered = repository.get_person_summaries()
    assert [summary.person_id for summary in ordered] == ["person-b", "person-a"]

    repository.replace_all(faces, persons)
    persisted = repository.get_person_summaries()
    assert [summary.person_id for summary in persisted] == ["person-b", "person-a"]


def test_identity_card_order_keeps_omitted_slots_and_survives_a_rebuild(tmp_path: Path) -> None:
    state = FaceStateRepository(tmp_path / "face_state.db")
    state.set_person_order(["alice", "bob"])
    assert state.get_identity_card_order() == ()
    state.set_identity_card_order(("person:alice", "pet:hidden", "pet:alice", "person:bob"))

    reordered = ("person:bob", "pet:hidden", "pet:alice", "person:alice")
    assert state.set_identity_card_order(("person:bob", "pet:alice", "person:alice")) == reordered
    assert state.get_person_order_map(["alice", "bob"]) == {"bob": 0, "alice": 1}

    state.sync_scan_results([], [])
    reopened = FaceStateRepository(state.db_path)
    assert reopened.get_identity_card_order() == reordered

    reopened.set_person_order(["alice", "bob"])
    assert reopened.get_identity_card_order() == ("person:alice", "pet:hidden", "pet:alice", "person:bob")


def test_first_identity_card_order_preserves_omitted_legacy_people(tmp_path: Path) -> None:
    state = FaceStateRepository(tmp_path / "face_state.db")
    state.set_person_order(["alice", "hidden-middle", "bob", "hidden-last"])
    assert state.get_identity_card_order() == ()

    visible_order = ("pet:miso", "person:alice", "person:bob")
    expected = ("pet:miso", "person:alice", "person:hidden-middle", "person:bob", "person:hidden-last")
    assert state.set_identity_card_order(visible_order) == expected

    reopened = FaceStateRepository(state.db_path)
    assert reopened.get_identity_card_order() == expected
    assert reopened.set_identity_card_order(visible_order) == expected


def test_existing_partial_identity_card_order_restores_omitted_legacy_people(tmp_path: Path) -> None:
    state = FaceStateRepository(tmp_path / "face_state.db")
    state.set_person_order(["alice", "hidden", "retired", "bob"])
    state.add_identity_redirect(source_kind="person", source_id="retired", target_kind="pet", target_id="miso")

    # Earlier shared-order writes skipped people outside the current view.
    visible_order = ("pet:miso", "person:alice", "person:bob")
    with closing(sqlite3.connect(state.db_path)) as conn:
        conn.executemany(
            "INSERT INTO identity_card_orders (identity_key, sort_order) VALUES (?, ?)",
            [(key, index) for index, key in enumerate(visible_order)],
        )
        conn.commit()

    expected = ("pet:miso", "person:alice", "person:hidden", "person:bob")
    assert state.get_identity_card_order() == expected
    assert state.set_identity_card_order(visible_order) == expected


def test_identity_card_order_follows_pet_and_cross_kind_merges(tmp_path: Path) -> None:
    state = FaceStateRepository(tmp_path / "face_state.db")
    state.set_identity_card_order(("pet:source", "person:anchor", "pet:target"))

    state.remap_pet_in_groups("source", "target")
    assert state.get_identity_card_order() == ("person:anchor", "pet:target")

    result = state.merge_identity_redirect_and_groups(
        source_kind="pet", source_id="target", target_kind="person", target_id="new"
    )
    assert result.succeeded
    assert state.get_identity_card_order() == ("person:anchor", "person:new")


def test_person_hidden_state_filters_summaries_and_persists_across_reload(tmp_path: Path) -> None:
    repository = FaceRepository(tmp_path / "face_index.db", tmp_path / "face_state.db")
    faces = [
        _face_record(
            face_id="face-a",
            asset_id="asset-a",
            asset_rel="album/a.jpg",
            person_id="person-a",
        ),
        _face_record(
            face_id="face-b",
            asset_id="asset-b",
            asset_rel="album/b.jpg",
            person_id="person-b",
        ),
    ]
    persons = [
        _person_record(person_id="person-a", key_face_id="face-a", face_count=1, name="Alice"),
        _person_record(person_id="person-b", key_face_id="face-b", face_count=1, name="Bob"),
    ]
    repository.replace_all(faces, persons)

    assert repository.set_person_hidden("person-b", True) is True

    visible = repository.get_person_summaries()
    hidden_included = repository.get_person_summaries(include_hidden=True)

    assert [summary.person_id for summary in visible] == ["person-a"]
    assert {summary.person_id: summary.is_hidden for summary in hidden_included} == {
        "person-a": False,
        "person-b": True,
    }

    repository.replace_all(faces, persons)
    persisted = repository.get_person_summaries(include_hidden=True)
    assert {summary.person_id: summary.is_hidden for summary in persisted} == {
        "person-a": False,
        "person-b": True,
    }


def test_people_groups_persist_and_query_common_assets(tmp_path: Path) -> None:
    repository = FaceRepository(tmp_path / "face_index.db", tmp_path / "face_state.db")
    faces = [
        _face_record(
            face_id="face-a-shared-1",
            asset_id="asset-shared",
            asset_rel="album/shared.jpg",
            person_id="person-a",
        ),
        _face_record(
            face_id="face-a-shared-2",
            asset_id="asset-shared",
            asset_rel="album/shared.jpg",
            person_id="person-a",
        ),
        _face_record(
            face_id="face-b-shared",
            asset_id="asset-shared",
            asset_rel="album/shared.jpg",
            person_id="person-b",
        ),
        _face_record(
            face_id="face-a-only",
            asset_id="asset-a",
            asset_rel="album/a.jpg",
            person_id="person-a",
        ),
        _face_record(
            face_id="face-b-only",
            asset_id="asset-b",
            asset_rel="album/b.jpg",
            person_id="person-b",
        ),
    ]
    persons = [
        _person_record(
            person_id="person-a",
            key_face_id="face-a-shared-1",
            face_count=3,
            name="Alice",
        ),
        _person_record(
            person_id="person-b",
            key_face_id="face-b-shared",
            face_count=2,
            name="Bob",
        ),
    ]
    repository.replace_all(faces, persons)

    group = repository.create_group(["person-a", "person-b", "person-a"])
    assert group is not None
    assert group.member_person_ids == ("person-a", "person-b")
    assert repository.state_repository is not None
    assert repository.state_repository.has_group_asset_cache(group.group_id) is True
    assert repository.state_repository.get_group_asset_ids(group.group_id) == ["asset-shared"]

    duplicate = repository.create_group(["person-b", "person-a"])
    assert duplicate is not None
    assert duplicate.group_id == group.group_id
    assert duplicate.member_person_ids == ("person-a", "person-b")

    assert repository.get_common_asset_ids_for_group(group.group_id) == ["asset-shared"]
    assert repository.get_group_cover_asset_id(group.group_id) == "asset-shared"

    updated_faces = [
        _face_record(
            face_id="face-a-updated-shared",
            asset_id="asset-updated-shared",
            asset_rel="album/updated-shared.jpg",
            person_id="person-a",
        ),
        _face_record(
            face_id="face-b-updated-shared",
            asset_id="asset-updated-shared",
            asset_rel="album/updated-shared.jpg",
            person_id="person-b",
        ),
    ]
    updated_persons = [
        _person_record(
            person_id="person-a",
            key_face_id="face-a-updated-shared",
            face_count=1,
            name="Alice",
        ),
        _person_record(
            person_id="person-b",
            key_face_id="face-b-updated-shared",
            face_count=1,
            name="Bob",
        ),
    ]
    repository.replace_all(updated_faces, updated_persons)
    persisted = repository.list_groups()
    assert len(persisted) == 1
    assert persisted[0].group_id == group.group_id
    assert repository.get_common_asset_ids_for_group(group.group_id) == ["asset-updated-shared"]


def test_group_cover_can_be_customized_without_rescan_overwrite(tmp_path: Path) -> None:
    repository = FaceRepository(tmp_path / "face_index.db", tmp_path / "face_state.db")
    faces = [
        _face_record(
            face_id="face-a-older",
            asset_id="asset-older",
            asset_rel="album/older.jpg",
            person_id="person-a",
        ),
        _face_record(
            face_id="face-b-older",
            asset_id="asset-older",
            asset_rel="album/older.jpg",
            person_id="person-b",
        ),
        _face_record(
            face_id="face-a-newer",
            asset_id="asset-newer",
            asset_rel="album/newer.jpg",
            person_id="person-a",
        ),
        _face_record(
            face_id="face-b-newer",
            asset_id="asset-newer",
            asset_rel="album/newer.jpg",
            person_id="person-b",
        ),
    ]
    persons = [
        _person_record(
            person_id="person-a",
            key_face_id="face-a-newer",
            face_count=2,
            name="Alice",
        ),
        _person_record(
            person_id="person-b",
            key_face_id="face-b-newer",
            face_count=2,
            name="Bob",
        ),
    ]
    repository.replace_all(faces, persons)

    group = repository.create_group(["person-a", "person-b"])
    assert group is not None
    assert repository.get_common_asset_ids_for_group(group.group_id) == [
        "asset-newer",
        "asset-older",
    ]
    assert repository.get_group_cover_asset_id(group.group_id) == "asset-newer"

    assert repository.set_group_cover_asset(group.group_id, "asset-older") is True
    assert repository.get_group_cover_asset_id(group.group_id) == "asset-older"

    repository.replace_all(faces, persons)
    assert repository.get_group_cover_asset_id(group.group_id) == "asset-older"


def test_group_card_order_persists_across_reload(tmp_path: Path) -> None:
    repository = FaceRepository(tmp_path / "face_index.db", tmp_path / "face_state.db")
    faces = [
        _face_record(
            face_id="face-a-shared",
            asset_id="asset-ab",
            asset_rel="album/ab.jpg",
            person_id="person-a",
        ),
        _face_record(
            face_id="face-b-shared",
            asset_id="asset-ab",
            asset_rel="album/ab.jpg",
            person_id="person-b",
        ),
        _face_record(
            face_id="face-b-other",
            asset_id="asset-bc",
            asset_rel="album/bc.jpg",
            person_id="person-b",
        ),
        _face_record(
            face_id="face-c-other",
            asset_id="asset-bc",
            asset_rel="album/bc.jpg",
            person_id="person-c",
        ),
    ]
    persons = [
        _person_record(person_id="person-a", key_face_id="face-a-shared", face_count=1, name="Alice"),
        _person_record(person_id="person-b", key_face_id="face-b-shared", face_count=2, name="Bob"),
        _person_record(person_id="person-c", key_face_id="face-c-other", face_count=1, name="Cara"),
    ]
    repository.replace_all(faces, persons)

    group_ab = repository.create_group(["person-a", "person-b"])
    group_bc = repository.create_group(["person-b", "person-c"])

    assert group_ab is not None
    assert group_bc is not None
    assert [group.group_id for group in repository.list_groups()] == [
        group_ab.group_id,
        group_bc.group_id,
    ]

    repository.set_group_order([group_bc.group_id, group_ab.group_id])

    reloaded = FaceRepository(tmp_path / "face_index.db", tmp_path / "face_state.db")
    assert [group.group_id for group in reloaded.list_groups()] == [
        group_bc.group_id,
        group_ab.group_id,
    ]


def test_delete_face_refreshes_surviving_group_asset_cache(tmp_path: Path) -> None:
    repository = FaceRepository(tmp_path / "face_index.db", tmp_path / "face_state.db")
    faces = [
        _face_record(
            face_id="face-a-all",
            asset_id="asset-all",
            asset_rel="album/all.jpg",
            person_id="person-a",
        ),
        _face_record(
            face_id="face-b-all",
            asset_id="asset-all",
            asset_rel="album/all.jpg",
            person_id="person-b",
        ),
        _face_record(
            face_id="face-c-all",
            asset_id="asset-all",
            asset_rel="album/all.jpg",
            person_id="person-c",
        ),
        _face_record(
            face_id="face-b-pair",
            asset_id="asset-bc",
            asset_rel="album/bc.jpg",
            person_id="person-b",
        ),
        _face_record(
            face_id="face-c-pair",
            asset_id="asset-bc",
            asset_rel="album/bc.jpg",
            person_id="person-c",
        ),
    ]
    persons = [
        _person_record(person_id="person-a", key_face_id="face-a-all", face_count=1, name="Alice"),
        _person_record(person_id="person-b", key_face_id="face-b-pair", face_count=2, name="Bob"),
        _person_record(person_id="person-c", key_face_id="face-c-pair", face_count=2, name="Cara"),
    ]
    repository.replace_all(faces, persons)
    assert repository.state_repository is not None
    repository.state_repository.sync_scan_results(persons, faces)

    group = repository.create_group(["person-a", "person-b", "person-c"])

    assert group is not None
    assert repository.state_repository.get_group_asset_ids(group.group_id) == ["asset-all"]

    result = repository.delete_face("face-a-all")

    assert result is not None
    persisted_group = repository.get_group(group.group_id)
    assert persisted_group is not None
    assert persisted_group.member_person_ids == ("person-b", "person-c")
    assert set(repository.state_repository.get_group_asset_ids(group.group_id)) == {
        "asset-all",
        "asset-bc",
    }
    assert set(repository.get_common_asset_ids_for_group(group.group_id)) == {
        "asset-all",
        "asset-bc",
    }


def test_delete_group_removes_group_and_cached_assets(tmp_path: Path) -> None:
    repository = FaceRepository(tmp_path / "face_index.db", tmp_path / "face_state.db")
    faces = [
        _face_record(
            face_id="face-a-shared",
            asset_id="asset-shared",
            asset_rel="album/shared.jpg",
            person_id="person-a",
        ),
        _face_record(
            face_id="face-b-shared",
            asset_id="asset-shared",
            asset_rel="album/shared.jpg",
            person_id="person-b",
        ),
    ]
    persons = [
        _person_record(person_id="person-a", key_face_id="face-a-shared", face_count=1, name="Alice"),
        _person_record(person_id="person-b", key_face_id="face-b-shared", face_count=1, name="Bob"),
    ]
    repository.replace_all(faces, persons)
    group = repository.create_group(["person-a", "person-b"])
    assert group is not None

    deleted, removed_group, asset_ids = repository.delete_group(group.group_id)

    assert deleted is True
    assert removed_group is not None
    assert removed_group.group_id == group.group_id
    assert asset_ids == ["asset-shared"]
    assert repository.list_groups() == []


def test_merge_persons_rewrites_group_memberships_and_deduplicates_groups(tmp_path: Path) -> None:
    repository = FaceRepository(tmp_path / "face_index.db", tmp_path / "face_state.db")
    faces = [
        _face_record(
            face_id="face-a-ab",
            asset_id="asset-ab",
            asset_rel="album/ab.jpg",
            person_id="person-a",
        ),
        _face_record(
            face_id="face-b-ab",
            asset_id="asset-ab",
            asset_rel="album/ab.jpg",
            person_id="person-b",
        ),
        _face_record(
            face_id="face-b-bc",
            asset_id="asset-bc",
            asset_rel="album/bc.jpg",
            person_id="person-b",
        ),
        _face_record(
            face_id="face-c-bc",
            asset_id="asset-bc",
            asset_rel="album/bc.jpg",
            person_id="person-c",
            embedding=np.asarray([0.0, 1.0, 0.0], dtype=np.float32),
        ),
    ]
    persons = [
        _person_record(person_id="person-a", key_face_id="face-a-ab", face_count=1, name="Alice"),
        _person_record(person_id="person-b", key_face_id="face-b-ab", face_count=2, name="Bob"),
        _person_record(
            person_id="person-c",
            key_face_id="face-c-bc",
            face_count=1,
            name="Carol",
            embedding=np.asarray([0.0, 1.0, 0.0], dtype=np.float32),
        ),
    ]
    repository.replace_all(faces, persons)

    group_ab = repository.create_group(["person-a", "person-b"])
    group_bc = repository.create_group(["person-b", "person-c"])
    assert group_ab is not None
    assert group_bc is not None

    merged, group_redirects = repository.merge_persons_with_redirects("person-a", "person-c")

    assert merged is True
    assert group_redirects[group_ab.group_id] == group_bc.group_id
    groups = repository.list_groups()
    assert len(groups) == 1
    assert groups[0].group_id == group_bc.group_id
    assert groups[0].member_person_ids == ("person-b", "person-c")
    assert repository.get_common_asset_ids_for_group(group_bc.group_id) == [
        "asset-bc",
        "asset-ab",
    ]


def test_merge_persons_rejects_mismatched_hidden_state(tmp_path: Path) -> None:
    repository = FaceRepository(tmp_path / "face_index.db", tmp_path / "face_state.db")
    faces = [
        _face_record(
            face_id="face-a",
            asset_id="asset-a",
            asset_rel="album/a.jpg",
            person_id="person-a",
        ),
        _face_record(
            face_id="face-b",
            asset_id="asset-b",
            asset_rel="album/b.jpg",
            person_id="person-b",
        ),
    ]
    persons = [
        _person_record(person_id="person-a", key_face_id="face-a", face_count=1, name="Alice"),
        _person_record(person_id="person-b", key_face_id="face-b", face_count=1, name="Bob"),
    ]
    repository.replace_all(faces, persons)
    assert repository.set_person_hidden("person-a", True) is True

    merged, redirects = repository.merge_persons_with_redirects("person-a", "person-b")

    assert merged is False
    assert redirects == {}
    summaries = repository.get_person_summaries(include_hidden=True)
    assert {s.person_id: s.is_hidden for s in summaries} == {"person-a": True, "person-b": False}


def test_merge_persons_fills_blank_target_name_from_source(tmp_path: Path) -> None:
    repository = FaceRepository(tmp_path / "face_index.db", tmp_path / "face_state.db")
    faces = [
        _face_record(
            face_id="face-a",
            asset_id="asset-a",
            asset_rel="album/a.jpg",
            person_id="person-a",
        ),
        _face_record(
            face_id="face-b",
            asset_id="asset-b",
            asset_rel="album/b.jpg",
            person_id="person-b",
        ),
    ]
    repository.replace_all(
        faces,
        [
            _person_record(
                person_id="person-a", key_face_id="face-a", face_count=1, name="Alice"
            ),
            _person_record(
                person_id="person-b", key_face_id="face-b", face_count=1, name=None
            ),
        ],
    )

    merged, _redirects = repository.merge_persons_with_redirects("person-a", "person-b")

    assert merged is True
    summaries = repository.get_person_summaries()
    assert [(summary.person_id, summary.name) for summary in summaries] == [
        ("person-b", "Alice")
    ]


def test_list_asset_face_annotations_returns_only_matching_asset(tmp_path: Path) -> None:
    repository = FaceRepository(tmp_path / "face_index.db", tmp_path / "face_state.db")
    faces = [
        _face_record(
            face_id="face-a",
            asset_id="asset-a",
            asset_rel="album/a.jpg",
            person_id="person-a",
        ),
        _face_record(
            face_id="face-b",
            asset_id="asset-b",
            asset_rel="album/b.jpg",
            person_id="person-b",
        ),
    ]
    persons = [
        _person_record(person_id="person-a", key_face_id="face-a", face_count=1, name=None),
        _person_record(person_id="person-b", key_face_id="face-b", face_count=1, name="Bob"),
    ]
    repository.replace_all(faces, persons)

    annotations = repository.list_asset_face_annotations("asset-a")

    assert len(annotations) == 1
    assert annotations[0].face_id == "face-a"
    assert annotations[0].person_id == "person-a"
    assert annotations[0].display_name is None
    assert annotations[0].box_w == 80
    assert annotations[0].image_width == 400


def test_face_scan_session_leaves_runtime_snapshot_unchanged_until_commit(tmp_path: Path) -> None:
    repository = FaceRepository(tmp_path / "face_index.db", tmp_path / "face_state.db")
    embedding_a = np.asarray([1.0, 0.0, 0.0], dtype=np.float32)
    embedding_b = np.asarray([0.0, 1.0, 0.0], dtype=np.float32)
    initial_faces = [
        _face_record(
            face_id="face-a-shared",
            asset_id="asset-shared",
            asset_rel="album/shared.jpg",
            person_id="person-a",
            embedding=embedding_a,
            face_key="face-key-a-shared",
        ),
        _face_record(
            face_id="face-b-shared",
            asset_id="asset-shared",
            asset_rel="album/shared.jpg",
            person_id="person-b",
            embedding=embedding_b,
            face_key="face-key-b-shared",
        ),
    ]
    initial_persons = [
        _person_record(
            person_id="person-a",
            key_face_id="face-a-shared",
            face_count=1,
            name="Alice",
            embedding=embedding_a,
        ),
        _person_record(
            person_id="person-b",
            key_face_id="face-b-shared",
            face_count=1,
            name="Bob",
            embedding=embedding_b,
        ),
    ]
    repository.replace_all(initial_faces, initial_persons)
    assert repository.state_repository is not None
    repository.state_repository.sync_scan_results(initial_persons, initial_faces)

    group = repository.create_group(["person-a", "person-b"])
    assert group is not None

    session = FaceScanSession()
    done_ids, retry_ids = session.stage_detection_results(
        [
            DetectedAssetFaces(
                asset_id="asset-new-shared",
                asset_rel="album/new-shared.jpg",
                faces=[
                    _face_record(
                        face_id="face-a-new-shared",
                        asset_id="asset-new-shared",
                        asset_rel="album/new-shared.jpg",
                        person_id=None,
                        embedding=np.asarray([0.98, 0.02, 0.0], dtype=np.float32),
                        face_key="face-key-a-new-shared",
                    ),
                    _face_record(
                        face_id="face-b-new-shared",
                        asset_id="asset-new-shared",
                        asset_rel="album/new-shared.jpg",
                        person_id=None,
                        embedding=np.asarray([0.02, 0.98, 0.0], dtype=np.float32),
                        face_key="face-key-b-new-shared",
                    ),
                ],
            )
        ]
    )

    assert done_ids == ["asset-new-shared"]
    assert retry_ids == []
    assert repository.get_common_asset_ids_for_group(group.group_id) == ["asset-shared"]

    session.commit(repository, distance_threshold=0.6, min_samples=2)

    summaries = repository.get_person_summaries()
    assert {summary.person_id for summary in summaries} == {"person-a", "person-b"}
    assert repository.get_common_asset_ids_for_group(group.group_id) == [
        "asset-new-shared",
        "asset-shared",
    ]


def test_face_scan_session_preserves_group_id_and_custom_cover_after_commit(tmp_path: Path) -> None:
    repository = FaceRepository(tmp_path / "face_index.db", tmp_path / "face_state.db")
    embedding_a = np.asarray([1.0, 0.0, 0.0], dtype=np.float32)
    embedding_b = np.asarray([0.0, 1.0, 0.0], dtype=np.float32)
    initial_faces = [
        _face_record(
            face_id="face-a-shared",
            asset_id="asset-shared",
            asset_rel="album/shared.jpg",
            person_id="person-a",
            embedding=embedding_a,
            face_key="face-key-a-shared",
        ),
        _face_record(
            face_id="face-b-shared",
            asset_id="asset-shared",
            asset_rel="album/shared.jpg",
            person_id="person-b",
            embedding=embedding_b,
            face_key="face-key-b-shared",
        ),
    ]
    initial_persons = [
        _person_record(
            person_id="person-a",
            key_face_id="face-a-shared",
            face_count=1,
            name="Alice",
            embedding=embedding_a,
        ),
        _person_record(
            person_id="person-b",
            key_face_id="face-b-shared",
            face_count=1,
            name="Bob",
            embedding=embedding_b,
        ),
    ]
    repository.replace_all(initial_faces, initial_persons)
    assert repository.state_repository is not None
    repository.state_repository.sync_scan_results(initial_persons, initial_faces)

    group = repository.create_group(["person-a", "person-b"])
    assert group is not None
    assert repository.set_group_cover_asset(group.group_id, "asset-shared") is True

    session = FaceScanSession()
    session.stage_detection_results(
        [
            DetectedAssetFaces(
                asset_id="asset-new-shared",
                asset_rel="album/new-shared.jpg",
                faces=[
                    _face_record(
                        face_id="face-a-new-shared",
                        asset_id="asset-new-shared",
                        asset_rel="album/new-shared.jpg",
                        person_id=None,
                        embedding=np.asarray([0.96, 0.04, 0.0], dtype=np.float32),
                        face_key="face-key-a-new-shared",
                    ),
                    _face_record(
                        face_id="face-b-new-shared",
                        asset_id="asset-new-shared",
                        asset_rel="album/new-shared.jpg",
                        person_id=None,
                        embedding=np.asarray([0.04, 0.96, 0.0], dtype=np.float32),
                        face_key="face-key-b-new-shared",
                    ),
                ],
            )
        ]
    )

    session.commit(repository, distance_threshold=0.6, min_samples=2)

    groups = repository.list_groups()
    assert len(groups) == 1
    assert groups[0].group_id == group.group_id
    assert repository.get_group_cover_asset_id(group.group_id) == "asset-shared"


def test_face_scan_session_rolls_back_runtime_snapshot_when_runtime_state_sync_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repository = FaceRepository(tmp_path / "face_index.db", tmp_path / "face_state.db")
    embedding_a = np.asarray([1.0, 0.0, 0.0], dtype=np.float32)
    embedding_b = np.asarray([0.0, 1.0, 0.0], dtype=np.float32)
    initial_faces = [
        _face_record(
            face_id="face-a-shared",
            asset_id="asset-shared",
            asset_rel="album/shared.jpg",
            person_id="person-a",
            embedding=embedding_a,
            face_key="face-key-a-shared",
        ),
        _face_record(
            face_id="face-b-shared",
            asset_id="asset-shared",
            asset_rel="album/shared.jpg",
            person_id="person-b",
            embedding=embedding_b,
            face_key="face-key-b-shared",
        ),
    ]
    initial_persons = [
        _person_record(
            person_id="person-a",
            key_face_id="face-a-shared",
            face_count=1,
            name="Alice",
            embedding=embedding_a,
        ),
        _person_record(
            person_id="person-b",
            key_face_id="face-b-shared",
            face_count=1,
            name="Bob",
            embedding=embedding_b,
        ),
    ]
    repository.replace_all(initial_faces, initial_persons)
    assert repository.state_repository is not None
    repository.state_repository.sync_scan_results(initial_persons, initial_faces)
    group = repository.create_group(["person-a", "person-b"])
    assert group is not None

    session = FaceScanSession()
    session.stage_detection_results(
        [
            DetectedAssetFaces(
                asset_id="asset-new-shared",
                asset_rel="album/new-shared.jpg",
                faces=[
                    _face_record(
                        face_id="face-a-new-shared",
                        asset_id="asset-new-shared",
                        asset_rel="album/new-shared.jpg",
                        person_id=None,
                        embedding=np.asarray([0.97, 0.03, 0.0], dtype=np.float32),
                        face_key="face-key-a-new-shared",
                    ),
                    _face_record(
                        face_id="face-b-new-shared",
                        asset_id="asset-new-shared",
                        asset_rel="album/new-shared.jpg",
                        person_id=None,
                        embedding=np.asarray([0.03, 0.97, 0.0], dtype=np.float32),
                        face_key="face-key-b-new-shared",
                    ),
                ],
            )
        ]
    )

    original_sync_runtime_state = repository.sync_runtime_state
    call_count = {"value": 0}

    def fail_once() -> None:
        call_count["value"] += 1
        if call_count["value"] == 1:
            raise RuntimeError("cache refresh failed")
        original_sync_runtime_state()

    monkeypatch.setattr(repository, "sync_runtime_state", fail_once)

    with pytest.raises(RuntimeError, match="cache refresh failed"):
        session.commit(repository, distance_threshold=0.6, min_samples=2)

    assert [summary.person_id for summary in repository.get_person_summaries()] == [
        "person-a",
        "person-b",
    ]
    assert repository.get_common_asset_ids_for_group(group.group_id) == ["asset-shared"]


def test_face_scan_session_rolls_back_runtime_snapshot_when_profile_sync_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repository = FaceRepository(tmp_path / "face_index.db", tmp_path / "face_state.db")
    embedding_a = np.asarray([1.0, 0.0, 0.0], dtype=np.float32)
    embedding_b = np.asarray([0.0, 1.0, 0.0], dtype=np.float32)
    initial_faces = [
        _face_record(
            face_id="face-a-shared",
            asset_id="asset-shared",
            asset_rel="album/shared.jpg",
            person_id="person-a",
            embedding=embedding_a,
            face_key="face-key-a-shared",
        ),
        _face_record(
            face_id="face-b-shared",
            asset_id="asset-shared",
            asset_rel="album/shared.jpg",
            person_id="person-b",
            embedding=embedding_b,
            face_key="face-key-b-shared",
        ),
    ]
    initial_persons = [
        _person_record(
            person_id="person-a",
            key_face_id="face-a-shared",
            face_count=1,
            name="Alice",
            embedding=embedding_a,
        ),
        _person_record(
            person_id="person-b",
            key_face_id="face-b-shared",
            face_count=1,
            name="Bob",
            embedding=embedding_b,
        ),
    ]
    repository.replace_all(initial_faces, initial_persons)
    assert repository.state_repository is not None
    repository.state_repository.sync_scan_results(initial_persons, initial_faces)
    group = repository.create_group(["person-a", "person-b"])
    assert group is not None

    session = FaceScanSession()
    session.stage_detection_results(
        [
            DetectedAssetFaces(
                asset_id="asset-new-shared",
                asset_rel="album/new-shared.jpg",
                faces=[
                    _face_record(
                        face_id="face-a-new-shared",
                        asset_id="asset-new-shared",
                        asset_rel="album/new-shared.jpg",
                        person_id=None,
                        embedding=np.asarray([0.96, 0.04, 0.0], dtype=np.float32),
                        face_key="face-key-a-new-shared",
                    ),
                    _face_record(
                        face_id="face-b-new-shared",
                        asset_id="asset-new-shared",
                        asset_rel="album/new-shared.jpg",
                        person_id=None,
                        embedding=np.asarray([0.04, 0.96, 0.0], dtype=np.float32),
                        face_key="face-key-b-new-shared",
                    ),
                ],
            )
        ]
    )

    original_sync_scan_results = repository.state_repository.sync_scan_results
    call_count = {"value": 0}

    def fail_once(persons: list[PersonRecord], faces: list[FaceRecord]) -> None:
        call_count["value"] += 1
        if call_count["value"] == 1:
            raise RuntimeError("profile sync failed")
        original_sync_scan_results(persons, faces)

    monkeypatch.setattr(repository.state_repository, "sync_scan_results", fail_once)

    with pytest.raises(RuntimeError, match="profile sync failed"):
        session.commit(repository, distance_threshold=0.6, min_samples=2)

    assert [summary.person_id for summary in repository.get_person_summaries()] == [
        "person-a",
        "person-b",
    ]
    assert repository.get_common_asset_ids_for_group(group.group_id) == ["asset-shared"]


def test_state_repository_backfills_profile_stability_from_face_keys_for_legacy_rows(
    tmp_path: Path,
) -> None:
    state_repository = FaceStateRepository(tmp_path / "face_state.db")
    state_repository.initialize()
    embedding = np.asarray([1.0, 0.0, 0.0], dtype=np.float32)
    timestamp = _now_iso()

    with sqlite3.connect(state_repository.db_path) as conn:
        conn.execute(
            """
            INSERT INTO person_profiles (
                person_id, name, center_embedding, embedding_dim,
                created_at, updated_at, sample_count, profile_state
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                "person-a",
                "Alice",
                sqlite3.Binary(embedding.tobytes()),
                int(embedding.shape[0]),
                timestamp,
                timestamp,
                0,
                "unstable",
            ),
        )
        conn.executemany(
            """
            INSERT INTO face_keys (face_key, person_id, asset_id, asset_rel, updated_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            [
                (f"face-key-{index}", "person-a", f"asset-{index}", f"album/{index}.jpg", timestamp)
                for index in range(3)
            ],
        )
        conn.commit()

    profiles = state_repository.get_profiles()

    assert len(profiles) == 1
    assert profiles[0].person_id == "person-a"
    assert profiles[0].sample_count == 3
    assert profiles[0].profile_state == "stable"


def test_state_repository_rebuilds_legacy_manual_faces_schema(tmp_path: Path) -> None:
    state_repository = FaceStateRepository(tmp_path / "face_state.db")
    timestamp = _now_iso()
    embedding = np.asarray([1.0, 0.0, 0.0], dtype=np.float32)
    with sqlite3.connect(state_repository.db_path) as conn:
        conn.execute(
            """
            CREATE TABLE manual_faces (
                face_id TEXT PRIMARY KEY,
                face_key TEXT NOT NULL,
                asset_id TEXT NOT NULL,
                asset_rel TEXT NOT NULL,
                box_x INTEGER NOT NULL,
                box_y INTEGER NOT NULL,
                box_w INTEGER NOT NULL,
                box_h INTEGER NOT NULL,
                confidence REAL NOT NULL,
                embedding BLOB NOT NULL,
                embedding_dim INTEGER NOT NULL,
                thumbnail_path TEXT,
                person_id TEXT NOT NULL,
                detected_at TEXT NOT NULL,
                image_width INTEGER NOT NULL,
                image_height INTEGER NOT NULL,
                is_manual INTEGER NOT NULL DEFAULT 1
            )
            """
        )
        conn.execute(
            """
            INSERT INTO manual_faces (
                face_id, face_key, asset_id, asset_rel, box_x, box_y, box_w, box_h,
                confidence, embedding, embedding_dim, thumbnail_path, person_id,
                detected_at, image_width, image_height, is_manual
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                "face-manual",
                "face-key-manual",
                "asset-a",
                "album/a.jpg",
                10,
                12,
                80,
                80,
                0.99,
                sqlite3.Binary(embedding.tobytes()),
                3,
                "thumbnails/face-manual.png",
                "person-a",
                timestamp,
                400,
                300,
                1,
            ),
        )
        conn.commit()

    state_repository.initialize()

    with sqlite3.connect(state_repository.db_path) as conn:
        columns = {row[1] for row in conn.execute("PRAGMA table_info(manual_faces)")}
        row_count = conn.execute("SELECT COUNT(*) FROM manual_faces").fetchone()[0]
    assert "embedding" not in columns
    assert "created_at" in columns
    assert row_count == 0


def test_delete_face_rejects_auto_face_and_removes_it_from_annotations(tmp_path: Path) -> None:
    repository = FaceRepository(tmp_path / "face_index.db", tmp_path / "face_state.db")
    face = _face_record(
        face_id="face-a",
        asset_id="asset-a",
        asset_rel="album/a.jpg",
        person_id="person-a",
    )
    person = _person_record(person_id="person-a", key_face_id="face-a", face_count=1, name="Alice")

    repository.replace_all([face], [person])
    assert repository.state_repository is not None
    repository.state_repository.sync_scan_results([person], [face])

    result = repository.delete_face("face-a")

    assert result is not None
    assert repository.list_asset_face_annotations("asset-a") == []
    assert repository.get_person_summaries() == []
    assert repository.state_repository.get_rejected_face_keys([face.face_key]) == {face.face_key}


def test_rejected_face_key_lookup_chunks_large_queries(tmp_path: Path) -> None:
    state_repository = FaceStateRepository(tmp_path / "face_state.db")
    rejected = {f"face-key-{index}" for index in (0, 450, 901, 1204)}
    for face_key in rejected:
        state_repository.reject_face_key(
            face_key,
            asset_id=f"asset-{face_key}",
            asset_rel=f"album/{face_key}.jpg",
        )

    face_keys = [f"face-key-{index}" for index in range(1205)]

    assert state_repository.get_rejected_face_keys(face_keys) == rejected


def test_delete_last_auto_face_repairs_default_cover_for_manual_only_person(tmp_path: Path) -> None:
    repository = FaceRepository(tmp_path / "face_index.db", tmp_path / "face_state.db")
    auto_face = _face_record(
        face_id="face-auto",
        asset_id="asset-auto",
        asset_rel="album/auto.jpg",
        person_id="person-a",
        thumbnail_path="thumbnails/auto.jpg",
    )
    manual_face = _manual_face_record(
        face_id="face-manual",
        asset_id="asset-manual",
        asset_rel="album/manual.jpg",
        person_id="person-b",
        thumbnail_path="thumbnails/manual.jpg",
    )
    person = _person_record(person_id="person-a", key_face_id="face-auto", face_count=1, name="Alice")

    repository.replace_all([auto_face], [person])
    assert repository.state_repository is not None
    repository.state_repository.sync_scan_results([person], [auto_face])
    repository.state_repository.add_manual_face(manual_face, person_name="Bob")

    assert repository.state_repository.get_person_cover_thumbnail_map(["person-a"]) == {
        "person-a": "thumbnails/auto.jpg"
    }
    moved = repository.move_face_to_person("face-manual", "person-a")
    assert moved is not None

    result = repository.delete_face("face-auto")

    assert result is not None
    summaries = repository.get_person_summaries()
    assert len(summaries) == 1
    assert summaries[0].person_id == "person-a"
    assert summaries[0].thumbnail_path == (tmp_path / "thumbnails/manual.jpg").resolve()
    cover = repository.state_repository.get_person_cover("person-a")
    assert cover is not None
    assert cover.face_id == "face-manual"
    assert cover.thumbnail_path == "thumbnails/manual.jpg"


def test_move_face_to_existing_person_updates_membership_and_group_cache(tmp_path: Path) -> None:
    repository = FaceRepository(tmp_path / "face_index.db", tmp_path / "face_state.db")
    face_a = _face_record(
        face_id="face-a",
        asset_id="asset-a",
        asset_rel="album/a.jpg",
        person_id="person-a",
    )
    face_b = _face_record(
        face_id="face-b",
        asset_id="asset-b",
        asset_rel="album/b.jpg",
        person_id="person-b",
    )
    person_a = _person_record(person_id="person-a", key_face_id="face-a", face_count=1, name="Alice")
    person_b = _person_record(person_id="person-b", key_face_id="face-b", face_count=1, name="Bob")

    repository.replace_all([face_a, face_b], [person_a, person_b])
    assert repository.state_repository is not None
    repository.state_repository.sync_scan_results([person_a, person_b], [face_a, face_b])
    group = repository.create_group(["person-a", "person-b"])
    assert group is not None

    result = repository.move_face_to_person("face-a", "person-b")

    assert result is not None
    summaries = {summary.person_id: summary for summary in repository.get_person_summaries()}
    assert set(summaries) == {"person-b"}
    assert summaries["person-b"].face_count == 2
    assert set(repository.get_asset_ids_by_person("person-b")) == {"asset-a", "asset-b"}
    annotations = repository.list_asset_face_annotations("asset-a")
    assert len(annotations) == 1
    assert annotations[0].person_id == "person-b"
    assert repository.list_groups() == []
    assert result.group_redirects == {group.group_id: None}


def test_move_manual_face_to_new_person_creates_separate_cluster(tmp_path: Path) -> None:
    repository = FaceRepository(tmp_path / "face_index.db", tmp_path / "face_state.db")
    assert repository.state_repository is not None
    manual_a = _manual_face_record(
        face_id="manual-a",
        asset_id="asset-a",
        asset_rel="album/a.jpg",
        person_id="person-a",
        thumbnail_path="thumbnails/manual-a.png",
    )
    manual_b = _manual_face_record(
        face_id="manual-b",
        asset_id="asset-b",
        asset_rel="album/b.jpg",
        person_id="person-a",
        thumbnail_path="thumbnails/manual-b.png",
    )
    repository.state_repository.add_manual_face(manual_a, person_name="Alice")
    repository.state_repository.add_manual_face(manual_b)

    result = repository.move_face_to_new_person("manual-a", "person-new", "Alicia")

    assert result is not None
    summaries = {summary.person_id: summary for summary in repository.get_person_summaries()}
    assert set(summaries) == {"person-a", "person-new"}
    assert summaries["person-a"].face_count == 1
    assert summaries["person-new"].face_count == 1
    annotations_a = repository.list_asset_face_annotations("asset-a")
    assert len(annotations_a) == 1
    assert annotations_a[0].person_id == "person-new"
    assert annotations_a[0].display_name == "Alicia"


def test_face_scan_session_keeps_manual_faces_out_of_runtime_rescan(tmp_path: Path) -> None:
    repository = FaceRepository(tmp_path / "face_index.db", tmp_path / "face_state.db")
    auto_face = _face_record(
        face_id="face-auto",
        asset_id="asset-a",
        asset_rel="album/a.jpg",
        person_id="person-a",
        face_key="face-key-auto",
    )
    manual_face = _manual_face_record(
        face_id="face-manual",
        asset_id="asset-a",
        asset_rel="album/a.jpg",
        person_id="person-b",
        thumbnail_path="thumbnails/face-manual.png",
    )

    repository.replace_all(
        [auto_face],
        [_person_record(person_id="person-a", key_face_id="face-auto", face_count=1, name="Alice")],
    )
    assert repository.state_repository is not None
    repository.state_repository.sync_scan_results(
        [_person_record(person_id="person-a", key_face_id="face-auto", face_count=1, name="Alice")],
        [auto_face],
    )
    repository.state_repository.upsert_manual_face(manual_face)

    session = FaceScanSession()
    session.stage_detection_results(
        [
            DetectedAssetFaces(
                asset_id="asset-a",
                asset_rel="album/a.jpg",
                faces=[],
            )
        ]
    )

    session.commit(repository, distance_threshold=0.6, min_samples=1)

    assert repository.get_all_faces() == []
    manual_faces = {face.face_id: face for face in repository.state_repository.get_manual_faces()}
    assert set(manual_faces) == {"face-manual"}
    assert manual_faces["face-manual"].asset_id == "asset-a"


def test_face_scan_session_skips_rejected_face_keys_on_rescan(tmp_path: Path) -> None:
    repository = FaceRepository(tmp_path / "face_index.db", tmp_path / "face_state.db")
    face = _face_record(
        face_id="face-a",
        asset_id="asset-a",
        asset_rel="album/a.jpg",
        person_id="person-a",
    )
    person = _person_record(person_id="person-a", key_face_id="face-a", face_count=1, name="Alice")

    repository.replace_all([face], [person])
    assert repository.state_repository is not None
    repository.state_repository.sync_scan_results([person], [face])
    repository.delete_face("face-a")

    rescanned_face = _face_record(
        face_id="face-a-rescan",
        asset_id="asset-a",
        asset_rel="album/a.jpg",
        person_id=None,
        face_key=face.face_key,
    )
    session = FaceScanSession()
    session.stage_detection_results(
        [
            DetectedAssetFaces(
                asset_id="asset-a",
                asset_rel="album/a.jpg",
                faces=[rescanned_face],
            )
        ]
    )

    session.commit(repository, distance_threshold=0.6, min_samples=1)

    assert repository.get_all_faces() == []
    assert repository.get_person_summaries() == []


def test_get_person_ids_for_asset_ids_chunks_large_sqlite_in_queries(tmp_path: Path) -> None:
    repository = FaceRepository(tmp_path / "face_index.db")
    face_count = 1005
    faces = [
        _face_record(
            face_id=f"face-{index}",
            asset_id=f"asset-{index:04d}",
            asset_rel=f"album/{index:04d}.jpg",
            person_id=f"person-{index:04d}",
        )
        for index in range(face_count)
    ]
    persons = [
        _person_record(
            person_id=f"person-{index:04d}",
            key_face_id=f"face-{index}",
            face_count=1,
            name=f"Person {index:04d}",
        )
        for index in range(face_count)
    ]
    repository.replace_all(faces, persons)

    person_ids = repository.get_person_ids_for_asset_ids(
        [f"asset-{index:04d}" for index in range(face_count)]
    )

    assert person_ids == [f"person-{index:04d}" for index in range(face_count)]


def test_cross_identity_group_failure_rolls_back_redirect(
    tmp_path: Path,
    monkeypatch,
) -> None:
    state_repository = FaceStateRepository(tmp_path / "face_state.db")
    state_repository.initialize()

    def fail_group_remap(*_args, **_kwargs):
        raise sqlite3.OperationalError("forced group remap failure")

    monkeypatch.setattr(
        state_repository,
        "_remap_groups_for_merged_identity",
        fail_group_remap,
    )

    with pytest.raises(sqlite3.OperationalError, match="forced group remap failure"):
        state_repository.merge_identity_redirect_and_groups(
            source_kind="person",
            source_id="person-a",
            target_kind="pet",
            target_id="pet-a",
        )

    assert state_repository.get_identity_redirects() == []


def test_cross_identity_redirect_ensure_is_idempotent_and_rejects_conflict(
    tmp_path: Path,
) -> None:
    state_repository = FaceStateRepository(tmp_path / "face_state.db")

    applied = state_repository.merge_identity_redirect_and_groups(
        source_kind="person",
        source_id="person-a",
        target_kind="pet",
        target_id="pet-a",
    )
    repeated = state_repository.merge_identity_redirect_and_groups(
        source_kind="person",
        source_id="person-a",
        target_kind="pet",
        target_id="pet-a",
    )
    conflict = state_repository.merge_identity_redirect_and_groups(
        source_kind="person",
        source_id="person-a",
        target_kind="pet",
        target_id="pet-b",
    )

    assert applied.status == "applied"
    assert repeated.status == "already_applied"
    assert repeated.succeeded is True
    assert conflict.status == "conflict"
    assert conflict.succeeded is False
