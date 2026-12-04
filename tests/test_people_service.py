from __future__ import annotations

import logging
import sqlite3
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import numpy as np
import pytest
from PIL import Image

from iPhoto.application.services.recognition_merge_service import RecognitionMergeService
from iPhoto.application.services.recognition_query_service import RecognitionQueryService
from iPhoto.bootstrap.library_asset_lifecycle_service import LibraryAssetLifecycleService
from iPhoto.bootstrap.library_people_service import (
    create_people_asset_repository,
    create_people_service,
)
from iPhoto.bootstrap.library_pet_service import create_pet_service
from iPhoto.cache.index_store import get_global_repository, reset_global_repository
from iPhoto.config import RECENTLY_DELETED_DIR_NAME, WORK_DIR_NAME
from iPhoto.gui.ui.widgets.recognition_annotations import (
    face_annotation_adapter,
    pet_annotation_adapter,
)
from iPhoto.library.workers.face_scan_worker import FaceScanWorker
from iPhoto.library.workers.scanner_worker import ScannerSignals, ScannerWorker
from iPhoto.people.errors import FaceModelUnavailableError, FaceRuntimeUnavailableError
from iPhoto.people.index_coordinator import (
    PeopleSnapshotCommittedError,
    get_people_index_coordinator,
    reset_people_index_coordinators,
)
from iPhoto.people.pipeline import DetectedAssetFaces, FaceClusterPipeline
from iPhoto.people.records import AssetFaceAnnotation
from iPhoto.people.repository import FaceRecord, FaceRepository, ManualFaceRecord, PersonRecord
from iPhoto.people.scan_session import FaceScanSession
from iPhoto.people.service import PeopleService, face_library_paths, shared_face_model_dir
from iPhoto.people.state_repository import FaceStateRepository
from iPhoto.people.status import FaceScanStatus, FaceScanStatusCode
from iPhoto.pets.index_coordinator import PetIndexCoordinator
from iPhoto.pets.records import PetDetectionRecord, PetRecord
from iPhoto.pets.repository import PetRepository
from iPhoto.pets.repository_utils import utc_now_iso
from iPhoto.pets.service import pet_library_paths
from iPhoto.recognition.operation_journal import RecognitionOperationJournal
from iPhoto.utils.hashutils import compute_file_id
from iPhoto.utils.pathutils import ensure_work_dir


@pytest.fixture(autouse=True)
def _reset_global_repository() -> None:
    reset_global_repository()
    reset_people_index_coordinators()
    yield
    reset_global_repository()
    reset_people_index_coordinators()


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _face_record(*, face_id: str, asset_id: str, asset_rel: str, person_id: str) -> FaceRecord:
    embedding = np.asarray([1.0, 0.0, 0.0], dtype=np.float32)
    return FaceRecord(
        face_id=face_id,
        face_key=f"key-{face_id}",
        asset_id=asset_id,
        asset_rel=asset_rel,
        box_x=10,
        box_y=12,
        box_w=80,
        box_h=80,
        confidence=0.99,
        embedding=embedding,
        embedding_dim=int(embedding.shape[0]),
        thumbnail_path=None,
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


def _write_image(library_root: Path, rel_path: str, size: tuple[int, int] = (400, 300)) -> Path:
    image_path = library_root / rel_path
    image_path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", size, color=(120, 130, 140)).save(image_path)
    return image_path


@pytest.mark.parametrize("custom_cover", [False, True])
@pytest.mark.parametrize("manual_fallback", [False, True])
def test_trashed_person_cover_uses_remaining_photo_and_survives_restore(
    tmp_path: Path, custom_cover: bool, manual_fallback: bool
) -> None:
    library_root = tmp_path / "Library"
    source = _write_image(library_root, "album/cover.jpg")
    _write_image(library_root, "album/remaining.jpg")
    assets = get_global_repository(library_root)
    assets.write_rows(
        [
            {"id": "asset-cover", "rel": "album/cover.jpg", "face_status": "done"},
            {"id": "asset-remaining", "rel": "album/remaining.jpg", "face_status": "done"},
        ]
    )
    service = create_people_service(library_root)
    repository = service.repository()
    assert repository is not None
    paths = service.paths()
    assert paths is not None
    cover_crop = _write_image(paths.root_dir, "thumbnails/cover.jpg")
    remaining_crop = _write_image(paths.root_dir, "thumbnails/remaining.jpg")
    cover_face = replace(
        _face_record(
            face_id="face-cover",
            asset_id="asset-cover",
            asset_rel="album/cover.jpg",
            person_id="person-a",
        ),
        thumbnail_path="thumbnails/cover.jpg",
    )
    remaining_face = replace(
        _face_record(
            face_id="face-remaining",
            asset_id="asset-remaining",
            asset_rel="album/remaining.jpg",
            person_id="person-a",
        ),
        thumbnail_path="thumbnails/remaining.jpg",
    )
    repository.replace_all(
        [cover_face] if manual_fallback else [cover_face, remaining_face],
        [
            _person_record(
                person_id="person-a",
                key_face_id="face-remaining" if custom_cover and not manual_fallback else "face-cover",
                face_count=1 if manual_fallback else 2,
                name="Alice",
            )
        ],
    )
    if manual_fallback:
        assert repository.state_repository is not None
        repository.state_repository.upsert_manual_face(
            _manual_face_record(
                face_id="face-remaining",
                asset_id="asset-remaining",
                asset_rel="album/remaining.jpg",
                person_id="person-a",
                thumbnail_path="thumbnails/remaining.jpg",
            )
        )
    if custom_cover:
        assert service.set_cluster_cover("person-a", "face-cover")
    assert service.list_clusters()[0].thumbnail_path == cover_crop
    pets = create_pet_service(library_root)
    queries = RecognitionQueryService(library_root, people_service=service, pet_service=pets)
    assert queries.load_dashboard().people[0].thumbnail_path == cover_crop

    trash_root = library_root / RECENTLY_DELETED_DIR_NAME
    trash_root.mkdir()
    target = trash_root / source.name
    source.rename(target)
    lifecycle = LibraryAssetLifecycleService(
        library_root, scan_service=SimpleNamespace(pair_album=lambda _root: [])
    )
    deleted = lifecycle.apply_move(
        moved=[(source, target)],
        source_root=source.parent,
        destination_root=trash_root,
        trash_root=trash_root,
    )
    assert deleted.source_index_ok and deleted.destination_index_ok
    assert assets.get_rows_by_ids(["asset-cover"])["asset-cover"]["is_deleted"] == 1
    assert cover_crop.is_file()

    summary = service.list_clusters()[0]
    assert summary.thumbnail_path == remaining_crop
    assert summary.asset_count == 1
    assert summary.name == "Alice"
    assert service.load_dashboard()[0][0].thumbnail_path == remaining_crop
    queries.invalidate()
    assert queries.load_dashboard().people[0].thumbnail_path == remaining_crop
    restarted = create_people_service(library_root)
    try:
        assert restarted.list_clusters()[0].thumbnail_path == remaining_crop
    finally:
        restarted.shutdown()

    target.rename(source)
    restored = lifecycle.apply_move(
        moved=[(target, source)],
        source_root=trash_root,
        destination_root=source.parent,
        trash_root=trash_root,
        is_restore=True,
    )
    assert restored.source_index_ok and restored.destination_index_ok
    assert service.list_clusters()[0].thumbnail_path == cover_crop
    assert service.list_clusters()[0].asset_count == 2
    pets.shutdown()
    service.shutdown()


def test_restoring_one_duplicate_recovers_person_and_group_covers(tmp_path: Path) -> None:
    library_root = tmp_path / "Library"
    first = _write_image(library_root, "album/first.jpg")
    second = _write_image(library_root, "album/second.jpg")
    assert compute_file_id(first) == compute_file_id(second)
    asset_id = f"as_{compute_file_id(first)}"
    assets = get_global_repository(library_root)
    assets.write_rows(
        [
            {"id": asset_id, "rel": f"album/{path.name}", "face_status": "done"}
            for path in (first, second)
        ]
    )
    service = create_people_service(library_root)
    pets = create_pet_service(library_root)
    try:
        repository = service.repository()
        assert repository is not None
        crop = _write_image(repository.db_path.parent, "thumbnails/cover.jpg")
        repository.replace_all(
            [
                replace(
                    _face_record(
                        face_id=f"face-{key}",
                        asset_id=asset_id,
                        asset_rel="album/first.jpg",
                        person_id=f"person-{key}",
                    ),
                    thumbnail_path="thumbnails/cover.jpg",
                )
                for key in ("a", "b")
            ],
            [
                _person_record(
                    person_id=f"person-{key}", key_face_id=f"face-{key}", face_count=1, name=name
                )
                for key, name in (("a", "Alice"), ("b", "Bob"))
            ],
        )
        assert service.set_cluster_cover("person-a", "face-a")
        group = service.create_group(["person-a", "person-b"])
        assert group is not None
        assert service.set_group_cover(group.group_id, asset_id)
        state = repository.state_repository
        saved_cover = state.get_person_cover("person-a")
        queries = RecognitionQueryService(library_root, people_service=service, pet_service=pets)
        trash_root = library_root / RECENTLY_DELETED_DIR_NAME
        trash_root.mkdir()
        lifecycle = LibraryAssetLifecycleService(
            library_root, scan_service=SimpleNamespace(pair_album=lambda _root: [])
        )

        def move(source: Path, target: Path, *, restore: bool = False) -> None:
            source.rename(target)
            outcome = lifecycle.apply_move(
                moved=[(source, target)],
                source_root=source.parent,
                destination_root=target.parent,
                trash_root=trash_root,
                is_restore=restore,
            )
            assert outcome.source_index_ok and outcome.destination_index_ok
            queries.invalidate()

        move(second, trash_root / second.name)
        assert queries.load_dashboard().people[0].asset_count == 1
        move(first, trash_root / first.name)
        deleted = queries.load_dashboard()
        assert deleted.people == ()
        assert deleted.groups == ()

        move(trash_root / first.name, first, restore=True)

        assert assets.get_rows_by_rels(["album/first.jpg"])["album/first.jpg"]["is_deleted"] == 0
        deleted_rel = f"{RECENTLY_DELETED_DIR_NAME}/second.jpg"
        assert assets.get_rows_by_rels([deleted_rel])[deleted_rel]["is_deleted"] == 1
        restored = queries.load_dashboard()
        assert {summary.name for summary in restored.people} == {"Alice", "Bob"}
        assert all(
            summary.asset_count == 1 and summary.thumbnail_path == crop for summary in restored.people
        )
        assert service.cluster_asset_ids("person-a") == [asset_id]
        assert service.group_asset_ids(group.group_id) == [asset_id]
        assert restored.groups[0].asset_count == 1
        assert restored.groups[0].cover_asset_path == first
        assert service.get_group_summary(group.group_id).cover_asset_path == first
        assert state.get_person_cover("person-a") == saved_cover
        assert repository.get_group_cover_asset_id(group.group_id) == asset_id
        restarted = create_people_service(library_root)
        try:
            assert all(summary.thumbnail_path == crop for summary in restarted.list_clusters())
            assert restarted.list_groups()[0].cover_asset_path == first
        finally:
            restarted.shutdown()
    finally:
        pets.shutdown()
        service.shutdown()


@pytest.mark.parametrize("missing", [False, True])
def test_unavailable_person_cover_does_not_use_another_person_photo(
    tmp_path: Path, missing: bool
) -> None:
    library_root = tmp_path / "Library"
    assets = get_global_repository(library_root)
    assets.write_rows(
        [
            {"id": "asset-a", "rel": f"{RECENTLY_DELETED_DIR_NAME}/a.jpg", "is_deleted": 1},
            {"id": "asset-b", "rel": "album/b.jpg"},
        ]
    )
    if missing:
        assets.remove_rows([f"{RECENTLY_DELETED_DIR_NAME}/a.jpg"])
    service = create_people_service(library_root)
    repository = service.repository()
    assert repository is not None
    repository.replace_all(
        [
            replace(
                _face_record(
                    face_id=f"face-{key}",
                    asset_id=f"asset-{key}",
                    asset_rel=f"album/{key}.jpg",
                    person_id=f"person-{key}",
                ),
                thumbnail_path=f"thumbnails/{key}.jpg",
            )
            for key in ("a", "b")
        ],
        [
            _person_record(person_id=f"person-{key}", key_face_id=f"face-{key}", face_count=1)
            for key in ("a", "b")
        ],
    )
    assert service.set_cluster_cover("person-a", "face-a")

    summaries = {summary.person_id: summary for summary in service.list_clusters()}

    assert summaries["person-a"].thumbnail_path is None
    assert summaries["person-a"].asset_count == 0
    assert summaries["person-b"].thumbnail_path == repository.db_path.parent / "thumbnails/b.jpg"
    assert repository.state_repository.get_person_cover("person-a").asset_id == "asset-a"
    service.shutdown()


def test_valid_custom_cover_survives_missing_detection_until_source_is_removed(tmp_path: Path) -> None:
    library_root = tmp_path / "Library"
    assets = get_global_repository(library_root)
    assets.write_rows(
        [
            {"id": "asset-cover", "rel": "album/cover.jpg"},
            {"id": "asset-remaining", "rel": "album/remaining.jpg"},
        ]
    )
    service = create_people_service(library_root)
    repository = service.repository()
    assert repository is not None
    faces = [
        replace(
            _face_record(
                face_id=f"face-{key}",
                asset_id=f"asset-{key}",
                asset_rel=f"album/{key}.jpg",
                person_id="person-a",
            ),
            thumbnail_path=f"thumbnails/{key}.jpg",
        )
        for key in ("cover", "remaining")
    ]
    repository.replace_all(
        faces,
        [_person_record(person_id="person-a", key_face_id="face-remaining", face_count=2)],
    )
    assert service.set_cluster_cover("person-a", "face-cover")
    repository.replace_all(
        faces[1:],
        [_person_record(person_id="person-a", key_face_id="face-remaining", face_count=1)],
    )
    assert (
        service.list_clusters()[0].thumbnail_path
        == repository.db_path.parent / "thumbnails/cover.jpg"
    )

    assets.remove_rows(["album/cover.jpg"])

    assert (
        service.list_clusters()[0].thumbnail_path
        == repository.db_path.parent / "thumbnails/remaining.jpg"
    )
    service.shutdown()


@pytest.mark.parametrize("hidden_person", [False, True])
def test_empty_dashboard_restores_original_identities_without_models_after_cache_loss(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, hidden_person: bool
) -> None:
    from iPhoto.bootstrap.library_session import create_headless_library_session
    from iPhoto.gui.services.pinned_items_service import PinnedItemsService
    from iPhoto.settings.manager import SettingsManager

    root = tmp_path / "Library"
    source = _write_image(root, "album/source.jpg")
    asset_id = f"as_{compute_file_id(source)}"
    session = create_headless_library_session(root)
    store = get_global_repository(root)
    store.write_rows(
        [
            {
                "id": asset_id,
                "rel": "album/source.jpg",
                "media_type": 0,
                "face_status": "done",
                "pet_status": "done",
            }
        ]
    )
    people, pets = session.people, session.pets
    face_repo, pet_repo = people.repository(), pets.repository()
    face_crop = _write_image(face_repo.db_path.parent, "thumbnails/person.png")
    pet_crop = _write_image(pet_repo.db_path.parent, "thumbnails/pet.png")
    face_repo.replace_all(
        [
            replace(
                _face_record(
                    face_id=f"F{key}",
                    asset_id=asset_id,
                    asset_rel="album/source.jpg",
                    person_id=key,
                ),
                thumbnail_path="thumbnails/person.png",
            )
            for key in ("A", "B")
        ],
        [
            _person_record(person_id=key, key_face_id=f"F{key}", face_count=1, name=name)
            for key, name in (("A", "Alice"), ("B", "Bob"))
        ],
    )
    pet_repo.replace_all(
        [
            replace(
                _pet_detection_record(
                    detection_id="DP", asset_id=asset_id, asset_rel="album/source.jpg", pet_id="P"
                ),
                box_x=220,
                box_y=120,
                thumbnail_path="thumbnails/pet.png",
            )
        ],
        [_pet_record(pet_id="P", key_detection_id="DP", detection_count=1, name="Miso")],
    )
    assert pets.rename_pet("P", "Miso")
    assert people.set_cluster_cover("A", "FA")
    assert pets.set_pet_cover("P", "DP")
    group = people.create_group(["A", "B"])
    assert group is not None
    assert people.set_group_cover(group.group_id, asset_id)
    people.set_identity_card_order(("pet:P", "person:B", "person:A"))
    settings = SettingsManager(path=tmp_path / "settings.json")
    settings.load()
    pins = PinnedItemsService(settings)
    pins.pin_person("A", "Alice", library_root=root)
    pins.pin_pet("P", "Miso", library_root=root)
    pins.pin_group(group.group_id, "Friends", library_root=root)
    if hidden_person:
        assert people.set_cluster_hidden("A", True)
    queries = session.recognition_queries
    assert len(queries.load_dashboard(True).people) == 2
    assert len(queries.load_dashboard().pets) == 1
    trash = root / RECENTLY_DELETED_DIR_NAME
    trash.mkdir(exist_ok=True)
    target = trash / source.name
    lifecycle = LibraryAssetLifecycleService(
        root, scan_service=SimpleNamespace(pair_album=lambda _root: [])
    )
    source.rename(target)
    result = lifecycle.apply_move(
        moved=[(source, target)],
        source_root=source.parent,
        destination_root=trash,
        trash_root=trash,
    )
    assert result.source_index_ok and result.destination_index_ok
    empty = queries.load_dashboard()
    assert empty.people == empty.pets == empty.groups == ()
    assert queries.validate_identity_availability("person:A").state == "empty"
    assert queries.validate_identity_availability("pet:P").state == "empty"
    assert queries.validate_identity_availability(f"group:{group.group_id}").state == "empty"
    assert {candidate.identity_key for candidate in queries.load_identity_candidates(True)} == {
        "person:A",
        "person:B",
        "pet:P",
    }
    assert not pins.prune_missing_people_entities(
        root, person_ids=("A", "B"), pet_ids=("P",), group_ids=(group.group_id,)
    )
    assert len(pins.items_for_library(root)) == 3
    session.shutdown()
    for db in (face_repo.db_path, pet_repo.db_path):
        for suffix in ("", "-wal", "-shm"):
            Path(str(db) + suffix).unlink(missing_ok=True)
    face_crop.unlink()
    pet_crop.unlink()
    monkeypatch.setattr(
        "iPhoto.people.pipeline.FaceClusterPipeline.__init__",
        Mock(side_effect=AssertionError("model called")),
    )
    monkeypatch.setattr(
        "iPhoto.pets.pipeline.PetClusterPipeline.__init__",
        Mock(side_effect=AssertionError("model called")),
    )
    session = create_headless_library_session(root)
    try:
        queries = session.recognition_queries
        assert queries.load_dashboard().people == ()
        # An OS restore/copy can precede the watcher's destination index commit.
        original_copy = _write_image(root, "album/source.jpg")
        assert queries.validate_identity_availability("person:A").state == "unknown"
        original_copy.unlink()
        restored = root / "restored" / "renamed.jpg"
        restored.parent.mkdir()
        target.rename(restored)
        lifecycle = LibraryAssetLifecycleService(
            root, scan_service=SimpleNamespace(pair_album=lambda _root: [])
        )
        result = lifecycle.apply_move(
            moved=[(target, restored)],
            source_root=trash,
            destination_root=restored.parent,
            trash_root=trash,
            is_restore=True,
        )
        assert result.source_index_ok and result.destination_index_ok
        dashboard = queries.load_dashboard(True)
        assert {row.person_id: row.name for row in dashboard.people} == {"A": "Alice", "B": "Bob"}
        assert [(row.pet_id, row.name, row.asset_count) for row in dashboard.pets] == [
            ("P", "Miso", 1)
        ]
        assert dashboard.identity_order == ("pet:P", "person:B", "person:A")
        assert session.people.is_cluster_hidden("A") is hidden_person
        assert {row.person_id for row in queries.load_dashboard().people} == (
            {"B"} if hidden_person else {"A", "B"}
        )
        assert dashboard.groups[0].group_id == group.group_id
        assert dashboard.groups[0].cover_asset_path == restored
        assert queries.validate_identity_availability("person:A").state == "available"
        assert len(pins.items_for_library(root)) == 3
        assert queries.repair_cover_thumbnail(face_crop)
        assert queries.repair_cover_thumbnail(pet_crop)
        assert face_crop.is_file() and pet_crop.is_file()
        row = store.get_rows_by_ids([asset_id])[asset_id]
        assert row["face_status"] == row["pet_status"] == "done"
    finally:
        session.shutdown()


def test_external_media_reconciliation_hides_and_reactivates_saved_card(tmp_path: Path) -> None:
    from iPhoto.bootstrap.library_session import create_headless_library_session
    from iPhoto.bootstrap.library_recognition_restore import restore_saved_statuses

    root = tmp_path / "Library"
    source = _write_image(root, "album/a.jpg")
    asset_id = f"as_{compute_file_id(source)}"
    session = create_headless_library_session(root)
    try:
        assets = get_global_repository(root)
        assets.write_rows([{"id": asset_id, "rel": "album/a.jpg", "face_status": "done"}])
        repo = session.people.repository()
        repo.replace_all(
            [_face_record(face_id="F", asset_id=asset_id, asset_rel="album/a.jpg", person_id="A")],
            [_person_record(person_id="A", key_face_id="F", face_count=1, name="Alice")],
            completed_asset_ids=(asset_id,),
        )
        session.people.rename_cluster("A", "Alice")
        queries = session.recognition_queries
        assert queries.load_dashboard().people[0].person_id == "A"
        source.unlink()
        assert queries.validate_identity_availability("person:A").state == "empty"
        lifecycle = LibraryAssetLifecycleService(root)
        assert lifecycle.reconcile_missing_scan_rows(root / "album", []) == 1
        assert queries.load_dashboard().people == ()
        _write_image(root, "album/a.jpg")
        assert queries.validate_identity_availability("person:A").state == "unknown"
        rows = restore_saved_statuses(
            root, [{"id": asset_id, "rel": "album/a.jpg", "face_status": "pending"}], assets
        )
        assets.merge_scan_rows(rows)
        assert queries.load_dashboard().people[0].person_id == "A"
        assert assets.get_rows_by_ids([asset_id])[asset_id]["face_status"] == "done"
        offline = root.with_name("Offline")
        root.rename(offline)
        try:
            assert queries.validate_identity_availability("person:A").state == "unknown"
        finally:
            offline.rename(root)
    finally:
        session.shutdown()


@pytest.mark.parametrize("source", ["auto", "manual", "rescanned-auto"])
def test_restored_projection_preserves_current_cross_kind_assignment_and_redirect(
    recognition_edit_library, source: str, monkeypatch
) -> None:
    from iPhoto.bootstrap.library_session import create_headless_library_session
    from iPhoto.domain.recognition_edits import RecognitionEditStatus

    root, people, pets, edits, merges = recognition_edit_library
    face_id = "FB" if source == "manual" else "FA"
    assert (
        edits.reassign_annotation(_edit_request(people, "photo", face_id, "pet:P")).status
        == RecognitionEditStatus.CHANGED
    )
    if source == "rescanned-auto":
        _, _, face_id, _, _ = _replace_cross_kind_assignment_source(people, pets, "person")
    assert merges.merge("pet:P", "person:B").merged
    state = people.repository().state_repository
    saved = state.get_annotation_identity_assignments([("person", face_id)])
    redirected = state.get_identity_redirects()
    paths = (people.repository().db_path, pets.repository().db_path)
    people.shutdown()
    pets.shutdown()
    for db in paths:
        for suffix in ("", "-wal", "-shm"):
            Path(str(db) + suffix).unlink(missing_ok=True)
    monkeypatch.setattr(
        "iPhoto.people.pipeline.FaceClusterPipeline.__init__",
        Mock(side_effect=AssertionError("model called")),
    )
    monkeypatch.setattr(
        "iPhoto.pets.pipeline.PetClusterPipeline.__init__",
        Mock(side_effect=AssertionError("model called")),
    )
    session = create_headless_library_session(root)
    try:
        annotations = session.recognition_queries.load_asset_annotations("photo")
        restored = next(face for face in annotations.faces if face.face_id == face_id)
        assert (restored.canonical_identity_kind, restored.canonical_identity_id) == ("person", "B")
        restored_state = session.people.repository().state_repository
        assert restored_state.get_annotation_identity_assignments([("person", face_id)]) == saved
        assert restored_state.get_identity_redirects() == redirected
    finally:
        session.shutdown()


def test_restore_projection_does_not_resurrect_rejected_pet_detection(
    recognition_edit_library,
) -> None:
    from iPhoto.bootstrap.library_session import create_headless_library_session

    root, people, pets, _edits, _merges = recognition_edit_library
    assert pets.delete_detection("DP")
    path = pets.repository().db_path
    people.shutdown()
    pets.shutdown()
    for suffix in ("", "-wal", "-shm"):
        Path(str(path) + suffix).unlink(missing_ok=True)
    session = create_headless_library_session(root)
    try:
        assert session.pets.repository().get_detection("DP") is None
        assert not any(
            annotation.detection_id == "DP"
            for annotation in session.pets.list_asset_pet_annotations("pet-photo")
        )
    finally:
        session.shutdown()


def test_failed_asset_move_keeps_last_dashboard_until_index_is_repaired(
    tmp_path: Path, monkeypatch
) -> None:
    from iPhoto.bootstrap.library_session import create_headless_library_session

    root = tmp_path / "Library"
    source = _write_image(root, "album/a.jpg")
    returning = _write_image(root, f"{RECENTLY_DELETED_DIR_NAME}/b.jpg")
    session = create_headless_library_session(root)
    try:
        assets = get_global_repository(root)
        assets.write_rows(
            [
                {"id": "photo", "rel": "album/a.jpg", "face_status": "done"},
                {
                    "id": "restored",
                    "rel": f"{RECENTLY_DELETED_DIR_NAME}/b.jpg",
                    "face_status": "done",
                    "is_deleted": 1,
                },
            ]
        )
        session.people.repository().replace_all(
            [
                _face_record(
                    face_id="FA", asset_id="photo", asset_rel="album/a.jpg", person_id="A"
                ),
                _face_record(
                    face_id="FB", asset_id="restored", asset_rel="album/b.jpg", person_id="B"
                ),
            ],
            [
                _person_record(person_id="A", key_face_id="FA", face_count=1, name="Alice"),
                _person_record(person_id="B", key_face_id="FB", face_count=1, name="Bob"),
            ],
        )
        queries = session.recognition_queries
        assert queries.load_dashboard().people[0].person_id == "A"
        trash = root / RECENTLY_DELETED_DIR_NAME
        trash.mkdir(exist_ok=True)
        target = trash / "a.jpg"
        source.rename(target)
        lifecycle = LibraryAssetLifecycleService(
            root, scan_service=SimpleNamespace(pair_album=lambda _root: [])
        )
        monkeypatch.setattr(
            lifecycle,
            "_append_destination_rows",
            Mock(side_effect=sqlite3.OperationalError("index unavailable")),
        )
        outcome = lifecycle.apply_move(
            moved=[(source, target)],
            source_root=source.parent,
            destination_root=trash,
            trash_root=trash,
        )
        assert not outcome.destination_index_ok
        assert queries.load_dashboard().people[0].person_id == "A"
        assert queries.validate_identity_availability("person:A").state == "unknown"
        # One failed move must not postpone another identity's successful restore.
        restored = root / "album/b.jpg"
        returning.rename(restored)
        repair = LibraryAssetLifecycleService(
            root, scan_service=SimpleNamespace(pair_album=lambda _root: [])
        )
        result = repair.apply_move(
            moved=[(returning, restored)],
            source_root=trash,
            destination_root=restored.parent,
            trash_root=trash,
            is_restore=True,
        )
        assert result.source_index_ok and result.destination_index_ok
        assert {row.person_id for row in queries.load_dashboard().people} == {"A", "B"}
        assert queries.validate_identity_availability("person:B").state == "available"
        assert queries.validate_identity_availability("person:A").state == "unknown"
        target.rename(source)
        assets.append_rows([{"id": "photo", "rel": "album/a.jpg", "face_status": "done"}])
        assets.confirm_asset_availability()
        assert queries.validate_identity_availability("person:A").state == "available"
    finally:
        session.shutdown()


def test_empty_detection_results_and_pet_pipeline_metadata_survive_cache_loss(
    tmp_path: Path,
) -> None:
    from iPhoto.bootstrap.library_session import create_headless_library_session
    from iPhoto.bootstrap.library_recognition_restore import restore_saved_statuses
    from iPhoto.pets.pipeline import PET_DETECTOR_PIPELINE_VERSION, PET_CLUSTERING_PIPELINE_VERSION

    root = tmp_path / "Library"
    _write_image(root, "album/no-detections.jpg")
    session = create_headless_library_session(root)
    assets = get_global_repository(root)
    assets.write_rows([{"id": "empty-photo", "rel": "album/no-detections.jpg", "media_type": 0}])
    face_repo = session.people.repository()
    scan = FaceScanSession()
    scan.stage_detection_results([DetectedAssetFaces("empty-photo", "album/no-detections.jpg", [])])
    assert scan.commit(face_repo, distance_threshold=0.6, min_samples=1)
    pet_repo = session.pets.repository()
    pet_repo.set_scan_metadata_many(
        {
            "detector_pipeline_version": PET_DETECTOR_PIPELINE_VERSION,
            "clustering_pipeline_version": PET_CLUSTERING_PIPELINE_VERSION,
            "detector_migration_state": "complete",
        }
    )
    pet_repo.replace_assets_incrementally(["empty-photo"], [], distance_threshold=0.6)
    session.shutdown()
    assets.remove_rows(["album/no-detections.jpg"])
    for db in (face_repo.db_path, pet_repo.db_path):
        for suffix in ("", "-wal", "-shm"):
            Path(str(db) + suffix).unlink(missing_ok=True)
    session = create_headless_library_session(root)
    try:
        assert session.people.repository().get_all_faces() == []
        restored = session.pets.repository()
        assert restored.get_all_detections() == []
        assert (
            restored.get_scan_metadata("detector_pipeline_version") == PET_DETECTOR_PIPELINE_VERSION
        )
        assert (
            restored.get_scan_metadata("clustering_pipeline_version")
            == PET_CLUSTERING_PIPELINE_VERSION
        )
        rows = restore_saved_statuses(
            root, [{"id": "empty-photo", "rel": "album/no-detections.jpg", "media_type": 0}], assets
        )
        assets.merge_scan_rows(rows)
        row = assets.get_rows_by_ids(["empty-photo"])["empty-photo"]
        assert row["face_status"] == row["pet_status"] == "done"
    finally:
        session.shutdown()


def test_interrupted_projection_recovery_finishes_before_native_mutations(tmp_path: Path) -> None:
    from iPhoto.bootstrap.library_session import create_headless_library_session

    root = tmp_path / "Library"
    root.mkdir()
    session = create_headless_library_session(root)
    repo = session.people.repository()
    repo.replace_all(
        [_face_record(face_id="F", asset_id="photo", asset_rel="a.jpg", person_id="A")],
        [_person_record(person_id="A", key_face_id="F", face_count=1, name="Alice")],
    )
    assert session.recognition_mutations.try_prepare("people_restore_projection", {}) is not None
    path = repo.db_path
    session.shutdown()
    for suffix in ("", "-wal", "-shm"):
        Path(str(path) + suffix).unlink(missing_ok=True)
    session = create_headless_library_session(root)
    try:
        coordinator = session.people.coordinator
        assert coordinator.recovery_pending
        session.people.repository().initialize()
        assert not coordinator.recovery_pending
        assert session.people.rename_cluster("A", "Restored Alice")
        assert session.people.repository().get_person_summaries()[0].name == "Restored Alice"
        assert session.recognition_mutations.unfinished() == ()
    finally:
        session.shutdown()


def test_pet_identity_with_only_assigned_faces_survives_without_native_pet_members(
    recognition_edit_library,
) -> None:
    from iPhoto.domain.recognition_edits import RecognitionEditStatus

    root, people, pets, edits, _merges = recognition_edit_library
    face_repo = people.repository()
    face_repo.replace_all(
        [
            replace(face, thumbnail_path="thumbnails/FA.png") if face.face_id == "FA" else face
            for face in face_repo.get_all_faces()
        ],
        face_repo.get_all_person_records(),
    )
    crop = _write_image(face_repo.db_path.parent, "thumbnails/FA.png")
    assert pets.rename_pet("P", "Miso")
    assert (
        edits.reassign_annotation(_edit_request(people, "photo", "FA", "pet:P")).status
        == RecognitionEditStatus.CHANGED
    )
    assert pets.delete_detection("DP")
    summary = next(row for row in pets.load_dashboard()[0] if row.pet_id == "P")
    assert summary.name == "Miso"
    assert summary.asset_count == 1
    assert summary.thumbnail_path == crop
    assert pets.pet_asset_ids("P") == ["photo"]
    assert people.has_pet("P")


@pytest.mark.parametrize("custom_cover", [False, True])
def test_pet_fallback_cover_deletes_only_displayed_detection(
    recognition_edit_library, custom_cover
) -> None:
    root, _people, pets, _edits, _merges = recognition_edit_library
    repository = pets.repository()
    detections = [
        replace(row, thumbnail_path="thumbnails/original.png") if row.detection_id == "DP"
        else row
        for row in repository.get_all_detections()
    ]
    fallback = replace(
        _pet_detection_record(
            detection_id="DP2", asset_id="other-a", asset_rel="other-a.jpg", pet_id="P"
        ),
        thumbnail_path="thumbnails/fallback.png",
    )
    repository.replace_all(
        [*detections, fallback],
        [
            replace(row, detection_count=2, sample_count=2) if row.pet_id == "P" else row
            for row in repository.get_all_pet_records()
        ],
    )
    if custom_cover:
        assert pets.set_pet_cover("P", "DP")
    saved_cover = repository.state_repository.get_cover("P")
    assets = get_global_repository(root)
    with assets.transaction() as conn:
        conn.execute("UPDATE assets SET is_deleted = 1 WHERE id = 'pet-photo'")

    summary = next(row for row in pets.list_pets(include_candidates=True) if row.pet_id == "P")
    assert summary.cover_asset_id == "other-a"
    assert summary.thumbnail_path == repository.db_path.parent / fallback.thumbnail_path
    assert summary.key_detection_id == "DP2"
    assert repository.state_repository.get_cover("P") == saved_cover
    assert pets.delete_detection(summary.key_detection_id, expected_pet_id="P")
    assert repository.get_detection("DP") is not None
    assert repository.get_detection("DP2") is None
    assert repository.state_repository.get_rejected_pet_keys([fallback.pet_key]) == {
        fallback.pet_key
    }


@pytest.mark.parametrize("face_fallback", [False, True])
def test_pet_fallback_to_face_or_empty_cover_disables_detection_delete(
    recognition_edit_library, face_fallback
) -> None:
    from iPhoto.domain.recognition_edits import RecognitionEditStatus

    root, people, pets, edits, _merges = recognition_edit_library
    repository = pets.repository()
    repository.replace_all(
        [
            replace(row, thumbnail_path="thumbnails/original.png") if row.detection_id == "DP"
            else row
            for row in repository.get_all_detections()
        ],
        repository.get_all_pet_records(),
    )
    if face_fallback:
        face_repository = people.repository()
        face_repository.replace_all(
            [
                replace(row, thumbnail_path="thumbnails/fallback.png") if row.face_id == "FA2"
                else row
                for row in face_repository.get_all_faces()
            ],
            face_repository.get_all_person_records(),
        )
        assert edits.reassign_annotation(
            _edit_request(people, "other-a", "FA2", "pet:P")
        ).status == RecognitionEditStatus.CHANGED
    assets = get_global_repository(root)
    with assets.transaction() as conn:
        conn.execute("UPDATE assets SET is_deleted = 1 WHERE id = 'pet-photo'")

    summary = next(row for row in pets.list_pets(include_candidates=True) if row.pet_id == "P")
    assert summary.key_detection_id == ""
    if face_fallback:
        assert summary.cover_asset_id == "other-a"
        assert summary.thumbnail_path == face_repository.db_path.parent / "thumbnails/fallback.png"
    else:
        assert summary.cover_asset_id is None
        assert summary.thumbnail_path is None
    assert repository.get_detection("DP") is not None


def test_shutdown_cancels_bulk_restore_and_next_session_recovers(tmp_path, monkeypatch) -> None:
    import threading
    import time
    from iPhoto.bootstrap.library_session import create_headless_library_session
    from iPhoto.recognition import restore_snapshot

    root = tmp_path / "Library"
    root.mkdir()
    session = create_headless_library_session(root)
    repo = session.people.repository()
    repo.replace_all(
        [_face_record(face_id="F", asset_id="photo", asset_rel="a.jpg", person_id="A")],
        [_person_record(person_id="A", key_face_id="F", face_count=1, name="Alice")],
    )
    with repo._connect() as conn:
        conn.execute("DELETE FROM recognition_projection_meta WHERE key = 'ready'")
    session.shutdown()
    session = create_headless_library_session(root)
    people = session.people
    entered = threading.Event()
    errors = []
    original = restore_snapshot.capture_snapshot

    def wait_for_shutdown(*args, is_cancelled=None, **kwargs):
        assert is_cancelled is not None
        entered.set()
        deadline = time.monotonic() + 3
        while not is_cancelled() and time.monotonic() < deadline:
            time.sleep(0.005)
        assert is_cancelled()
        raise restore_snapshot.RestoreCancelledError("library closed")

    monkeypatch.setattr(restore_snapshot, "capture_snapshot", wait_for_shutdown)

    def read():
        try:
            people.repository().initialize()
        except Exception as exc:
            errors.append(exc)

    reader = threading.Thread(target=read)
    reader.start()
    assert entered.wait(2)
    started = time.monotonic()
    session.shutdown()
    reader.join(2)
    assert not reader.is_alive()
    assert time.monotonic() - started < 1
    assert len(errors) == 1 and isinstance(errors[0], restore_snapshot.RestoreCancelledError)
    monkeypatch.setattr(restore_snapshot, "capture_snapshot", original)
    session = create_headless_library_session(root)
    try:
        assert session.people.repository().get_person_summaries()[0].name == "Alice"
        assert session.recognition_mutations.unfinished() == ()
    finally:
        session.shutdown()


def test_bulk_restore_does_not_block_interactive_mutation_admission(tmp_path) -> None:
    import threading
    import time
    from iPhoto.recognition.mutation_coordinator import RecognitionMutationCoordinator

    coordinator = RecognitionMutationCoordinator(tmp_path)
    entered, release = threading.Event(), threading.Event()

    def background():
        with coordinator.restore_projection_scope():
            entered.set()
            release.wait(3)

    worker = threading.Thread(target=background)
    worker.start()
    try:
        assert entered.wait(2)
        started = time.monotonic()
        with coordinator.try_mutation_scope() as acquired:
            assert not acquired
        assert time.monotonic() - started < 0.5
    finally:
        release.set()
        worker.join(2)
        coordinator.close()


def _person_record(
    *, person_id: str, key_face_id: str, face_count: int, name: str | None = None
) -> PersonRecord:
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


def _pet_record(*, pet_id: str, key_detection_id: str, detection_count: int, name: str | None = None) -> PetRecord:
    embedding = np.asarray([1.0, 0.0, 0.0], dtype=np.float32)
    timestamp = utc_now_iso()
    return PetRecord(
        pet_id=pet_id,
        name=name,
        key_detection_id=key_detection_id,
        detection_count=detection_count,
        center_embedding=embedding,
        embedding_dim=int(embedding.shape[0]),
        created_at=timestamp,
        updated_at=timestamp,
        sample_count=detection_count,
    )


def _pet_detection_record(
    *,
    detection_id: str,
    asset_id: str,
    asset_rel: str,
    pet_id: str,
) -> PetDetectionRecord:
    embedding = np.asarray([1.0, 0.0, 0.0], dtype=np.float32)
    return PetDetectionRecord(
        detection_id=detection_id,
        pet_key=f"key-{detection_id}",
        asset_id=asset_id,
        asset_rel=asset_rel,
        box_x=10,
        box_y=12,
        box_w=80,
        box_h=80,
        confidence=0.99,
        embedding=embedding,
        embedding_dim=int(embedding.shape[0]),
        embedding_model="dinov2_vits14",
        detector_model="yolox_nano_coco",
        thumbnail_path=None,
        pet_id=pet_id,
        detected_at=utc_now_iso(),
        image_width=400,
        image_height=300,
    )


def _face_record_with_embedding(
    *,
    face_id: str,
    face_key: str,
    asset_id: str,
    asset_rel: str,
    person_id: str | None,
    embedding: np.ndarray,
) -> FaceRecord:
    return FaceRecord(
        face_id=face_id,
        face_key=face_key,
        asset_id=asset_id,
        asset_rel=asset_rel,
        box_x=10,
        box_y=12,
        box_w=80,
        box_h=80,
        confidence=0.99,
        embedding=embedding,
        embedding_dim=int(embedding.shape[0]),
        thumbnail_path=None,
        person_id=person_id,
        detected_at=_now_iso(),
        image_width=400,
        image_height=300,
    )


def _person_record_with_embedding(
    *,
    person_id: str,
    key_face_id: str,
    face_count: int,
    name: str | None,
    embedding: np.ndarray,
) -> PersonRecord:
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


def test_face_library_paths_live_under_dot_iphoto(tmp_path: Path) -> None:
    paths = face_library_paths(tmp_path)

    assert paths.root_dir == tmp_path / WORK_DIR_NAME / "faces"
    assert paths.index_db_path == paths.root_dir / "face_index.db"
    assert paths.state_db_path == paths.root_dir / "face_state.db"
    assert paths.thumbnail_dir == paths.root_dir / "thumbnails"
    assert paths.model_dir == shared_face_model_dir()


def test_default_shared_face_model_dir_can_be_overridden(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    model_dir = tmp_path / "face-models"

    monkeypatch.setenv("IPHOTO_FACE_MODEL_DIR", str(model_dir))

    assert shared_face_model_dir() == model_dir


def test_people_service_rename_merge_and_build_query(tmp_path: Path) -> None:
    library_root = tmp_path / "Library"
    library_root.mkdir()

    global_repo = get_global_repository(library_root)
    global_repo.write_rows(
        [
            {"rel": "album/a.jpg", "id": "asset-a", "media_type": 0, "face_status": "done"},
            {"rel": "album/b.jpg", "id": "asset-b", "media_type": 0, "face_status": "done"},
        ]
    )

    service = create_people_service(library_root)
    repository = service.repository()
    assert repository is not None

    face_a = _face_record(
        face_id="face-a", asset_id="asset-a", asset_rel="album/a.jpg", person_id="person-a"
    )
    face_b = _face_record(
        face_id="face-b", asset_id="asset-b", asset_rel="album/b.jpg", person_id="person-b"
    )
    person_a = _person_record(person_id="person-a", key_face_id="face-a", face_count=1)
    person_b = _person_record(person_id="person-b", key_face_id="face-b", face_count=1, name="Bob")
    repository.replace_all([face_a, face_b], [person_a, person_b])

    service.rename_cluster("person-a", "Alice")
    summaries = service.list_clusters()
    assert {summary.person_id: summary.name for summary in summaries}["person-a"] == "Alice"

    query = service.build_cluster_query("person-a")
    assert query.asset_ids == ["asset-a"]

    assert service.merge_clusters("person-a", "person-b") is True
    merged = service.list_clusters()
    assert len(merged) == 1
    assert merged[0].person_id == "person-b"
    assert merged[0].face_count == 2
    assert merged[0].name == "Bob"


def test_people_service_summary_asset_count_matches_filtered_query(tmp_path: Path) -> None:
    library_root = tmp_path / "Library"
    library_root.mkdir()
    get_global_repository(library_root).write_rows(
        [{"rel": "album/a.jpg", "id": "asset-a", "media_type": 0, "face_status": "done"}]
    )
    service = create_people_service(library_root)
    repository = service.repository()
    assert repository is not None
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
    person = _person_record(
        person_id="person-a",
        key_face_id="face-a",
        face_count=2,
        name="Alice",
    )
    repository.replace_all([face_a, face_b], [person])

    summaries = service.list_clusters()

    assert summaries[0].asset_count == 1
    assert service.build_cluster_query("person-a").asset_ids == ["asset-a"]


def test_people_service_creates_groups_and_queries_common_assets(tmp_path: Path) -> None:
    library_root = tmp_path / "Library"
    library_root.mkdir()

    global_repo = get_global_repository(library_root)
    global_repo.write_rows(
        [
            {
                "rel": "album/shared.jpg",
                "id": "asset-shared",
                "media_type": 0,
                "face_status": "done",
            },
            {
                "rel": "album/a.jpg",
                "id": "asset-a",
                "media_type": 0,
                "face_status": "done",
            },
        ]
    )

    service = create_people_service(library_root)
    repository = service.repository()
    assert repository is not None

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
        _face_record(
            face_id="face-a-missing",
            asset_id="asset-missing",
            asset_rel="album/missing.jpg",
            person_id="person-a",
        ),
        _face_record(
            face_id="face-b-missing",
            asset_id="asset-missing",
            asset_rel="album/missing.jpg",
            person_id="person-b",
        ),
        _face_record(
            face_id="face-a-only",
            asset_id="asset-a",
            asset_rel="album/a.jpg",
            person_id="person-a",
        ),
    ]
    persons = [
        _person_record(
            person_id="person-a",
            key_face_id="face-a-shared",
            face_count=3,
            name="Alice",
        ),
        _person_record(
            person_id="person-b",
            key_face_id="face-b-shared",
            face_count=2,
            name=None,
        ),
    ]
    repository.replace_all(faces, persons)

    assert service.create_group(["person-a"]) is None
    group = service.create_group(["person-a", "person-b"])
    assert group is not None
    assert group.name == "Alice"
    assert group.member_person_ids == ("person-a", "person-b")
    assert group.asset_count == 1
    assert group.cover_asset_path == library_root / "album/shared.jpg"

    listed = service.list_groups()
    assert len(listed) == 1
    assert listed[0].group_id == group.group_id

    query = service.build_group_query(group.group_id)
    assert query.asset_ids == ["asset-shared"]
    assert service.has_group(group.group_id) is True
    assert service.get_group_summary(group.group_id) is not None
    assert service.has_group("missing-group") is False


def test_people_service_creates_mixed_person_pet_group_with_common_assets(tmp_path: Path) -> None:
    library_root = tmp_path / "Library"
    library_root.mkdir()
    global_repo = get_global_repository(library_root)
    global_repo.write_rows(
        [
            {
                "rel": "album/shared.jpg",
                "id": "asset-shared",
                "media_type": 0,
                "face_status": "done",
                "pet_status": "done",
            },
            {
                "rel": "album/person-only.jpg",
                "id": "asset-person-only",
                "media_type": 0,
                "face_status": "done",
                "pet_status": "done",
            },
            {
                "rel": "album/pet-only.jpg",
                "id": "asset-pet-only",
                "media_type": 0,
                "face_status": "done",
                "pet_status": "done",
            },
        ]
    )

    service = create_people_service(library_root)
    repository = service.repository()
    assert repository is not None
    repository.replace_all(
        [
            _face_record(
                face_id="face-a-shared",
                asset_id="asset-shared",
                asset_rel="album/shared.jpg",
                person_id="person-a",
            ),
            _face_record(
                face_id="face-a-only",
                asset_id="asset-person-only",
                asset_rel="album/person-only.jpg",
                person_id="person-a",
            ),
        ],
        [
            _person_record(
                person_id="person-a",
                key_face_id="face-a-shared",
                face_count=2,
                name="Alice",
            )
        ],
    )

    pet_paths = pet_library_paths(library_root)
    pet_repository = PetRepository(pet_paths.index_db_path, pet_paths.state_db_path)
    pet_repository.replace_all(
        [
            _pet_detection_record(
                detection_id="det-shared",
                asset_id="asset-shared",
                asset_rel="album/shared.jpg",
                pet_id="pet-a",
            ),
            _pet_detection_record(
                detection_id="det-only",
                asset_id="asset-pet-only",
                asset_rel="album/pet-only.jpg",
                pet_id="pet-a",
            ),
        ],
        [
            _pet_record(
                pet_id="pet-a",
                key_detection_id="det-shared",
                detection_count=2,
                name="Miso",
            )
        ],
    )

    group = service.create_group(["person:person-a", "pet:pet-a"])

    assert group is not None
    assert [(member.kind, member.entity_id) for member in group.member_entities] == [
        ("person", "person-a"),
        ("pet", "pet-a"),
    ]
    assert [member.pet_id for member in group.pet_members] == ["pet-a"]
    assert service.build_group_query(group.group_id).asset_ids == ["asset-shared"]

    assert pet_repository.delete_detection("det-shared") is not None
    assert service.build_group_query(group.group_id).asset_ids == []


def test_people_service_uses_persisted_group_cover(tmp_path: Path) -> None:
    library_root = tmp_path / "Library"
    library_root.mkdir()

    global_repo = get_global_repository(library_root)
    global_repo.write_rows(
        [
            {
                "rel": "album/older.jpg",
                "id": "asset-older",
                "media_type": 0,
                "face_status": "done",
            },
            {
                "rel": "album/newer.jpg",
                "id": "asset-newer",
                "media_type": 0,
                "face_status": "done",
            },
        ]
    )

    service = create_people_service(library_root)
    repository = service.repository()
    assert repository is not None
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

    group = service.create_group(["person-a", "person-b"])
    assert group is not None
    assert group.cover_asset_path == library_root / "album/newer.jpg"

    assert service.set_group_cover(group.group_id, "asset-older") is True
    listed = service.list_groups()
    assert listed[0].cover_asset_path == library_root / "album/older.jpg"

    global_repo.append_rows(
        [{"id": "asset-older", "rel": "album/older.jpg", "is_deleted": 1}]
    )
    assert service.list_groups()[0].cover_asset_path == library_root / "album/newer.jpg"
    assert (
        service.get_group_summary(group.group_id).cover_asset_path == library_root / "album/newer.jpg"
    )
    assert service.list_groups()[0].asset_count == 1


def test_people_service_can_delete_group(tmp_path: Path) -> None:
    library_root = tmp_path / "Library"
    library_root.mkdir()

    global_repo = get_global_repository(library_root)
    global_repo.write_rows(
        [
            {"rel": "album/shared.jpg", "id": "asset-shared", "media_type": 0, "face_status": "done"},
        ]
    )

    service = create_people_service(library_root)
    repository = service.repository()
    assert repository is not None
    repository.replace_all(
        [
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
        ],
        [
            _person_record(person_id="person-a", key_face_id="face-a-shared", face_count=1, name="Alice"),
            _person_record(person_id="person-b", key_face_id="face-b-shared", face_count=1, name="Bob"),
        ],
    )
    group = service.create_group(["person-a", "person-b"])
    assert group is not None

    assert service.delete_group(group.group_id) is True
    assert service.list_groups() == []


def test_people_service_load_dashboard_reuses_cluster_snapshot_for_groups(tmp_path: Path) -> None:
    library_root = tmp_path / "Library"
    library_root.mkdir()

    global_repo = get_global_repository(library_root)
    global_repo.write_rows(
        [
            {"rel": "album/shared.jpg", "id": "asset-shared", "media_type": 0, "face_status": "done"},
            {"rel": "album/a.jpg", "id": "asset-a", "media_type": 0, "face_status": "pending"},
        ]
    )

    service = create_people_service(library_root)
    repository = service.repository()
    assert repository is not None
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
        _person_record(
            person_id="person-a",
            key_face_id="face-a-shared",
            face_count=1,
            name="Alice",
        ),
        _person_record(
            person_id="person-b",
            key_face_id="face-b-shared",
            face_count=1,
            name="Bob",
        ),
    ]
    repository.replace_all(faces, persons)
    group = service.create_group(["person-a", "person-b"])
    assert group is not None

    summaries, groups, pending = service.load_dashboard()

    assert [summary.person_id for summary in summaries] == ["person-a", "person-b"]
    assert len(groups) == 1
    assert groups[0].group_id == group.group_id
    assert groups[0].cover_asset_path == library_root / "album/shared.jpg"
    assert pending == 1


def test_people_service_can_hide_people_and_optionally_include_them(tmp_path: Path) -> None:
    library_root = tmp_path / "Library"
    library_root.mkdir()

    global_repo = get_global_repository(library_root)
    global_repo.write_rows(
        [
            {"rel": "album/a.jpg", "id": "asset-a", "media_type": 0, "face_status": "done"},
            {"rel": "album/b.jpg", "id": "asset-b", "media_type": 0, "face_status": "done"},
        ]
    )

    service = create_people_service(library_root)
    repository = service.repository()
    assert repository is not None
    repository.replace_all(
        [
            _face_record(face_id="face-a", asset_id="asset-a", asset_rel="album/a.jpg", person_id="person-a"),
            _face_record(face_id="face-b", asset_id="asset-b", asset_rel="album/b.jpg", person_id="person-b"),
        ],
        [
            _person_record(person_id="person-a", key_face_id="face-a", face_count=1, name="Alice"),
            _person_record(person_id="person-b", key_face_id="face-b", face_count=1, name="Bob"),
        ],
    )

    assert service.set_cluster_hidden("person-b", True) is True
    assert service.is_cluster_hidden("person-b") is True
    assert [summary.person_id for summary in service.list_clusters()] == ["person-a"]
    assert {summary.person_id: summary.is_hidden for summary in service.list_clusters(include_hidden=True)} == {
        "person-a": False,
        "person-b": True,
    }


def test_people_hidden_mutation_routes_through_index_coordinator(tmp_path: Path) -> None:
    coordinator = Mock()
    coordinator.set_person_hidden.return_value = True
    service = PeopleService(tmp_path, coordinator=coordinator)

    assert service.set_cluster_hidden("person-a", True) is True
    coordinator.set_person_hidden.assert_called_once_with("person-a", True)


def test_people_service_merge_rejects_hidden_state_difference(tmp_path: Path) -> None:
    library_root = tmp_path / "Library"
    library_root.mkdir()

    global_repo = get_global_repository(library_root)
    global_repo.write_rows(
        [
            {"rel": "album/a.jpg", "id": "asset-a", "media_type": 0, "face_status": "done"},
            {"rel": "album/b.jpg", "id": "asset-b", "media_type": 0, "face_status": "done"},
        ]
    )

    service = create_people_service(library_root)
    repository = service.repository()
    assert repository is not None
    repository.replace_all(
        [
            _face_record(face_id="face-a", asset_id="asset-a", asset_rel="album/a.jpg", person_id="person-a"),
            _face_record(face_id="face-b", asset_id="asset-b", asset_rel="album/b.jpg", person_id="person-b"),
        ],
        [
            _person_record(person_id="person-a", key_face_id="face-a", face_count=1, name="Alice"),
            _person_record(person_id="person-b", key_face_id="face-b", face_count=1, name="Bob"),
        ],
    )
    assert service.set_cluster_hidden("person-a", True) is True

    assert service.merge_clusters("person-a", "person-b") is False
    summaries = service.list_clusters(include_hidden=True, include_candidates=True)
    assert {s.person_id: s.is_hidden for s in summaries} == {"person-a": True, "person-b": False}
    assert service.set_cluster_hidden("person-b", True)
    assert service.merge_clusters("person-a", "person-b")


def test_pending_assignment_blocks_people_identity_mutations_then_merge_retargets(
    tmp_path: Path,
) -> None:
    library_root = tmp_path / "Library"
    library_root.mkdir()
    get_global_repository(library_root).write_rows(
        [
            {"rel": "album/a.jpg", "id": "asset-a", "media_type": 0},
            {"rel": "album/b.jpg", "id": "asset-b", "media_type": 0},
        ]
    )
    service = create_people_service(library_root)
    repository = service.repository()
    assert repository is not None
    repository.replace_all(
        [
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
        ],
        [
            _person_record(person_id="person-a", key_face_id="face-a", face_count=1),
            _person_record(person_id="person-b", key_face_id="face-b", face_count=1),
        ],
    )
    state = repository.state_repository
    assert state is not None
    assert state.set_annotation_identity_assignment(
        source_kind="pet",
        source_annotation_id="det-a",
        target_kind="person",
        target_id="person-a",
    )
    journal = RecognitionOperationJournal(
        ensure_work_dir(library_root) / "recognition" / "operations.db"
    )
    operation_id = journal.prepare(
        "recognition_detection_assignment",
        {
            "source_kind": "pet",
            "source_annotation_id": "det-a",
            "target_kind": "person",
            "target_id": "person-a",
        },
    )
    journal.transition(operation_id, "applying")

    assert service.merge_clusters("person-a", "person-b") is False
    assert service.delete_face("face-a") is False
    assert service.move_face_to_person("face-a", "person-b") is False
    assert service.move_face_to_new_person("face-a", "Blocked") is None
    coordinator = service.coordinator
    assert coordinator is not None
    assert coordinator.submit_detected_batch(
        [DetectedAssetFaces("asset-a", "album/a.jpg", [])],
        distance_threshold=0.6,
        min_samples=2,
    ) is None

    journal.commit_outbox(operation_id, {"kind": "recognition_detection_assignment"})
    journal.mark_published(operation_id)
    assert service.merge_clusters("person-a", "person-b") is True
    assignments = state.get_annotation_identity_assignments((("pet", "det-a"),))
    assert assignments[("pet", "det-a")] == ("person", "person-b")


@pytest.mark.parametrize("failure_point", ["state_sync", "group_refresh", "outbox"])
def test_people_runtime_mutation_recovers_forward_after_phase_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    failure_point: str,
) -> None:
    library_root = tmp_path / "Library"
    library_root.mkdir()
    service = create_people_service(library_root)
    repository = service.repository()
    assert repository is not None
    repository.replace_all(
        [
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
        ],
        [
            _person_record(person_id="person-a", key_face_id="face-a", face_count=1),
            _person_record(person_id="person-b", key_face_id="face-b", face_count=1),
        ],
    )
    recovery_group = service.create_group(["person-a", "person-b"])
    assert recovery_group is not None
    coordinator = service.coordinator
    assert coordinator is not None

    if failure_point == "state_sync":
        original = FaceStateRepository.sync_scan_results
        calls = 0

        def fail_once(self, persons, faces) -> None:
            nonlocal calls
            calls += 1
            if calls == 1:
                raise RuntimeError("injected state sync failure")
            original(self, persons, faces)

        monkeypatch.setattr(FaceStateRepository, "sync_scan_results", fail_once)
    elif failure_point == "group_refresh":
        original = FaceRepository.refresh_group_assets
        calls = 0

        def fail_once(self, group_id: str) -> list[str]:
            nonlocal calls
            calls += 1
            if calls == 1:
                raise RuntimeError("injected group refresh failure")
            return original(self, group_id)

        monkeypatch.setattr(FaceRepository, "refresh_group_assets", fail_once)
    else:
        original = coordinator._journal.commit_and_dispatch
        calls = 0

        def fail_once(operation_id: str, event: dict[str, object], dispatch) -> None:
            nonlocal calls
            calls += 1
            if calls == 1:
                raise RuntimeError("injected outbox failure")
            original(operation_id, event, dispatch)

        monkeypatch.setattr(coordinator._journal, "commit_and_dispatch", fail_once)

    with pytest.raises(RuntimeError, match="injected"):
        coordinator.move_face_to_person("face-a", "person-b")

    if failure_point == "state_sync":
        monkeypatch.setattr(FaceStateRepository, "sync_scan_results", original)
    elif failure_point == "group_refresh":
        monkeypatch.setattr(FaceRepository, "refresh_group_assets", original)
    assert coordinator.delete_face("missing-face") is None
    journal = RecognitionOperationJournal(
        ensure_work_dir(library_root) / "recognition" / "operations.db"
    )
    assert journal.unfinished() == ()

    reset_people_index_coordinators()
    recovered = get_people_index_coordinator(library_root)
    assert recovered.recovery_pending is False
    paths = face_library_paths(library_root)
    recovered_repository = FaceRepository(paths.index_db_path, paths.state_db_path)
    moved_face = next(
        face for face in recovered_repository.get_all_faces() if face.face_id == "face-a"
    )
    assert moved_face.person_id == "person-b"
    assert journal.unfinished() == ()


def test_people_runtime_marker_failure_rolls_back_runtime_transaction(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    library_root = tmp_path / "Library"
    library_root.mkdir()
    service = create_people_service(library_root)
    repository = service.repository()
    assert repository is not None
    repository.replace_all(
        [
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
        ],
        [
            _person_record(person_id="person-a", key_face_id="face-a", face_count=1),
            _person_record(person_id="person-b", key_face_id="face-b", face_count=1),
        ],
    )
    coordinator = service.coordinator
    assert coordinator is not None
    original = FaceRepository._write_runtime_commit

    def fail_marker(*_args, **_kwargs) -> None:
        raise RuntimeError("injected runtime marker failure")

    monkeypatch.setattr(
        FaceRepository,
        "_write_runtime_commit",
        staticmethod(fail_marker),
    )
    with pytest.raises(RuntimeError, match="runtime marker"):
        coordinator.move_face_to_person("face-a", "person-b")
    monkeypatch.setattr(
        FaceRepository,
        "_write_runtime_commit",
        staticmethod(original),
    )

    assert coordinator.delete_face("missing-face") is None
    current = FaceRepository(
        face_library_paths(library_root).index_db_path,
        face_library_paths(library_root).state_db_path,
    )
    face = next(face for face in current.get_all_faces() if face.face_id == "face-a")
    assert face.person_id == "person-a"
    journal = RecognitionOperationJournal(
        ensure_work_dir(library_root) / "recognition" / "operations.db"
    )
    assert journal.unfinished() == ()


def test_cross_merge_pet_into_person_redirects_pet_assets(tmp_path: Path) -> None:
    library_root = tmp_path / "Library"
    library_root.mkdir()
    get_global_repository(library_root).write_rows(
        [
            {"rel": "album/person.jpg", "id": "asset-person", "media_type": 0},
            {"rel": "album/pet.jpg", "id": "asset-pet", "media_type": 0},
        ]
    )
    people_service = create_people_service(library_root)
    people_repository = people_service.repository()
    assert people_repository is not None
    people_repository.replace_all(
        [
            _face_record(
                face_id="face-a",
                asset_id="asset-person",
                asset_rel="album/person.jpg",
                person_id="person-a",
            )
        ],
        [_person_record(person_id="person-a", key_face_id="face-a", face_count=1, name="Alice")],
    )
    pet_service = create_pet_service(library_root)
    pet_repository = pet_service.repository()
    assert pet_repository is not None
    pet_detection = _pet_detection_record(
        detection_id="det-a",
        asset_id="asset-pet",
        asset_rel="album/pet.jpg",
        pet_id="pet-a",
    )
    pet_repository.replace_all(
        [pet_detection],
        [_pet_record(pet_id="pet-a", key_detection_id="det-a", detection_count=1, name="Miso")],
    )

    result = people_service.merge_identities("pet:pet-a", "person:person-a")

    assert result is not None and result.merged is True
    assert [summary.pet_id for summary in pet_service.list_pets(include_hidden=True)] == []
    assert set(people_service.build_cluster_query("person-a").asset_ids) == {
        "asset-person",
        "asset-pet",
    }
    assert people_repository.get_asset_ids_by_people(("person-a",))["person-a"] == [
        "asset-person",
        "asset-pet",
    ]
    assert pet_service.build_pet_query("pet-a").asset_ids == []
    assert pet_repository.get_asset_ids_by_pets(("pet-a",))["pet-a"] == []
    pet_annotations = pet_service.list_asset_pet_annotations("asset-pet")
    assert len(pet_annotations) == 1
    assert pet_annotations[0].pet_id == "pet-a"
    assert pet_annotations[0].canonical_identity_kind == "person"
    assert pet_annotations[0].canonical_identity_id == "person-a"
    assert pet_annotations[0].canonical_display_name == "Alice"


def test_cross_merge_person_into_pet_redirects_person_assets(tmp_path: Path) -> None:
    library_root = tmp_path / "Library"
    library_root.mkdir()
    get_global_repository(library_root).write_rows(
        [
            {"rel": "album/person.jpg", "id": "asset-person", "media_type": 0},
            {"rel": "album/pet.jpg", "id": "asset-pet", "media_type": 0},
        ]
    )
    people_service = create_people_service(library_root)
    people_repository = people_service.repository()
    assert people_repository is not None
    people_repository.replace_all(
        [
            _face_record(
                face_id="face-a",
                asset_id="asset-person",
                asset_rel="album/person.jpg",
                person_id="person-a",
            )
        ],
        [_person_record(person_id="person-a", key_face_id="face-a", face_count=1, name="Alice")],
    )
    pet_service = create_pet_service(library_root)
    pet_repository = pet_service.repository()
    assert pet_repository is not None
    pet_detection = _pet_detection_record(
        detection_id="det-a",
        asset_id="asset-pet",
        asset_rel="album/pet.jpg",
        pet_id="pet-a",
    )
    pet_repository.replace_all(
        [pet_detection],
        [_pet_record(pet_id="pet-a", key_detection_id="det-a", detection_count=1, name="Miso")],
    )

    result = people_service.merge_identities("person:person-a", "pet:pet-a")

    assert result is not None and result.merged is True
    assert [summary.person_id for summary in people_service.list_clusters(include_hidden=True)] == []
    assert set(pet_service.build_pet_query("pet-a").asset_ids) == {
        "asset-pet",
        "asset-person",
    }
    assert people_service.build_cluster_query("person-a").asset_ids == []
    face_annotations = people_service.list_asset_face_annotations("asset-person")
    assert len(face_annotations) == 1
    assert face_annotations[0].person_id == "person-a"
    assert face_annotations[0].canonical_identity_kind == "pet"
    assert face_annotations[0].canonical_identity_id == "pet-a"
    assert face_annotations[0].canonical_display_name == "Miso"


def test_cross_merge_recovery_refreshes_cache_after_state_commit(
    tmp_path: Path,
    monkeypatch,
) -> None:
    original_refresh = FaceRepository.refresh_all_group_assets
    library_root = tmp_path / "Library"
    library_root.mkdir()
    people = create_people_service(library_root)
    people_repository = people.repository()
    assert people_repository is not None
    people_repository.replace_all(
        [
            _face_record(
                face_id="face-a",
                asset_id="asset-person",
                asset_rel="album/person.jpg",
                person_id="person-a",
            )
        ],
        [_person_record(person_id="person-a", key_face_id="face-a", face_count=1)],
    )
    pets = create_pet_service(library_root)
    pet_repository = pets.repository()
    assert pet_repository is not None
    detection = _pet_detection_record(
        detection_id="det-a",
        asset_id="asset-pet",
        asset_rel="album/pet.jpg",
        pet_id="pet-a",
    )
    pet_repository.replace_all(
        [detection],
        [_pet_record(pet_id="pet-a", key_detection_id="det-a", detection_count=1)],
    )
    merge_service = RecognitionMergeService(people, pets)

    def fail_refresh(_repository) -> None:
        raise RuntimeError("injected after state commit")

    monkeypatch.setattr(FaceRepository, "refresh_all_group_assets", fail_refresh)
    with pytest.raises(RuntimeError, match="injected after state commit"):
        merge_service.merge("pet:pet-a", "person:person-a")

    state = FaceStateRepository(face_library_paths(library_root).state_db_path)
    redirects = state.get_identity_redirects()
    assert [
        (redirect.source_kind, redirect.source_id, redirect.target_kind, redirect.target_id)
        for redirect in redirects
    ] == [("pet", "pet-a", "person", "person-a")]

    refresh_calls = 0
    def count_refresh(repository) -> None:
        nonlocal refresh_calls
        refresh_calls += 1
        original_refresh(repository)

    monkeypatch.setattr(FaceRepository, "refresh_all_group_assets", count_refresh)
    assert merge_service._journal is not None
    assert [operation.kind for operation in merge_service._journal.unfinished()] == [
        "recognition_merge"
    ]

    recovered = RecognitionMergeService(
        create_people_service(library_root),
        create_pet_service(library_root),
    )

    assert refresh_calls == 1
    assert recovered._journal is not None
    assert recovered._journal.unfinished() == ()
    recovered_outcome = recovered.merge("pet:pet-a", "person:person-a")
    assert recovered_outcome.merged is True
    assert refresh_calls == 1


def test_cross_kind_single_detection_assignment_preserves_source_and_identity(
    tmp_path: Path,
) -> None:
    library_root = tmp_path / "Library"
    library_root.mkdir()
    get_global_repository(library_root).write_rows(
        [
            {"rel": "album/person.jpg", "id": "asset-person", "media_type": 0},
            {"rel": "album/pet.jpg", "id": "asset-pet", "media_type": 0},
        ]
    )
    people_service = create_people_service(library_root)
    people_repository = people_service.repository()
    assert people_repository is not None
    people_repository.replace_all(
        [
            _face_record(
                face_id="face-a",
                asset_id="asset-person",
                asset_rel="album/person.jpg",
                person_id="person-a",
            )
        ],
        [
            _person_record(
                person_id="person-a",
                key_face_id="face-a",
                face_count=1,
                name="Alice",
            )
        ],
    )
    pet_service = create_pet_service(library_root)
    pet_repository = pet_service.repository()
    assert pet_repository is not None
    pet_detection = _pet_detection_record(
        detection_id="det-a",
        asset_id="asset-pet",
        asset_rel="album/pet.jpg",
        pet_id="pet-a",
    )
    pet_repository.replace_all(
        [pet_detection],
        [
            _pet_record(
                pet_id="pet-a",
                key_detection_id="det-a",
                detection_count=1,
                name="Miso",
            )
        ],
    )

    assert people_service.reassign_detection_identity(
        source_kind="pet",
        source_annotation_id="det-a",
        target_identity="person:person-a",
    )
    pet_annotation = pet_annotation_adapter(
        pet_service.list_asset_pet_annotations("asset-pet")[0]
    )
    assert pet_annotation.source_detection_kind == "pet"
    assert pet_annotation.source_annotation_id == "det-a"
    assert pet_annotation.person_id == "person:person-a"
    assert pet_annotation.canonical_display_name == "Alice"
    assert set(people_service.build_cluster_query("person-a").asset_ids) == {
        "asset-person",
        "asset-pet",
    }
    assert pet_service.build_pet_query("pet-a").asset_ids == []

    assert people_service.reassign_detection_identity(
        source_kind="person",
        source_annotation_id="face-a",
        target_identity="pet:pet-a",
    )
    face_annotation = face_annotation_adapter(
        people_service.list_asset_face_annotations("asset-person")[0]
    )
    assert face_annotation.source_detection_kind == "person"
    assert face_annotation.source_annotation_id == "face-a"
    assert face_annotation.person_id == "pet:pet-a"
    assert face_annotation.canonical_display_name == "Miso"
    assert people_service.build_cluster_query("person-a").asset_ids == ["asset-pet"]
    assert pet_service.build_pet_query("pet-a").asset_ids == ["asset-person"]
    assert people_repository.get_asset_ids_by_people(("person-a",))["person-a"] == [
        "asset-pet"
    ]
    assert pet_repository.get_asset_ids_by_pets(("pet-a",))["pet-a"] == [
        "asset-person"
    ]

    assert {item.person_id for item in people_service.list_clusters()} == {"person-a"}
    assert {item.pet_id for item in pet_service.list_pets()} == {"pet-a"}


def test_cross_kind_assignment_refreshes_target_and_source_group_assets(
    tmp_path: Path,
) -> None:
    library_root = tmp_path / "Library"
    library_root.mkdir()
    get_global_repository(library_root).write_rows(
        [
            {"rel": "album/own.jpg", "id": "asset-own", "media_type": 0},
            {"rel": "album/shared.jpg", "id": "asset-shared", "media_type": 0},
        ]
    )
    people = create_people_service(library_root)
    people_repository = people.repository()
    assert people_repository is not None
    people_repository.replace_all(
        [
            _face_record(
                face_id="face-a",
                asset_id="asset-own",
                asset_rel="album/own.jpg",
                person_id="person-a",
            ),
            _face_record(
                face_id="face-b",
                asset_id="asset-shared",
                asset_rel="album/shared.jpg",
                person_id="person-b",
            ),
        ],
        [
            _person_record(person_id="person-a", key_face_id="face-a", face_count=1),
            _person_record(person_id="person-b", key_face_id="face-b", face_count=1),
        ],
    )
    pets = create_pet_service(library_root)
    pet_repository = pets.repository()
    assert pet_repository is not None
    detection = _pet_detection_record(
        detection_id="det-a",
        asset_id="asset-shared",
        asset_rel="album/shared.jpg",
        pet_id="pet-a",
    )
    pet_repository.replace_all(
        [detection],
        [_pet_record(pet_id="pet-a", key_detection_id="det-a", detection_count=1)],
    )
    people_group = people.create_group(["person:person-a", "person:person-b"])
    mixed_group = people.create_group(["pet:pet-a", "person:person-b"])
    assert people_group is not None and mixed_group is not None
    assert people.group_asset_ids(people_group.group_id) == []
    assert people.group_asset_ids(mixed_group.group_id) == ["asset-shared"]

    assert people.reassign_detection_identity(
        source_kind="pet",
        source_annotation_id="det-a",
        target_identity="person:person-a",
    )

    assert people.group_asset_ids(people_group.group_id) == ["asset-shared"]
    assert people.group_asset_ids(mixed_group.group_id) == []

    assert people.reassign_detection_identity(
        source_kind="person",
        source_annotation_id="face-b",
        target_identity="pet:pet-a",
    )
    reverse_group = people.create_group(["pet:pet-a", "person:person-a"])
    assert reverse_group is not None
    assert people.group_asset_ids(reverse_group.group_id) == ["asset-shared"]
    assert people.build_cluster_query("person-b").asset_ids == []


@pytest.mark.parametrize("recovery_owner", ["people", "pets"])
def test_assignment_recovery_refreshes_source_and_target_group_assets(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    recovery_owner: str,
) -> None:
    library_root = tmp_path / "Library"
    library_root.mkdir()
    get_global_repository(library_root).write_rows(
        [
            {"rel": "album/own.jpg", "id": "asset-own", "media_type": 0},
            {"rel": "album/shared.jpg", "id": "asset-shared", "media_type": 0},
        ]
    )
    people = create_people_service(library_root)
    people_repository = people.repository()
    assert people_repository is not None
    people_repository.replace_all(
        [
            _face_record(
                face_id="face-a",
                asset_id="asset-own",
                asset_rel="album/own.jpg",
                person_id="person-a",
            ),
            _face_record(
                face_id="face-b",
                asset_id="asset-shared",
                asset_rel="album/shared.jpg",
                person_id="person-b",
            ),
        ],
        [
            _person_record(person_id="person-a", key_face_id="face-a", face_count=1),
            _person_record(person_id="person-b", key_face_id="face-b", face_count=1),
        ],
    )
    pets = create_pet_service(library_root)
    pet_repository = pets.repository()
    assert pet_repository is not None
    detection = _pet_detection_record(
        detection_id="det-a",
        asset_id="asset-shared",
        asset_rel="album/shared.jpg",
        pet_id="pet-a",
    )
    pet_repository.replace_all(
        [detection],
        [_pet_record(pet_id="pet-a", key_detection_id="det-a", detection_count=1)],
    )
    target_group = people.create_group(["person:person-a", "person:person-b"])
    source_group = people.create_group(["pet:pet-a", "person:person-b"])
    assert target_group is not None and source_group is not None
    assert people.group_asset_ids(target_group.group_id) == []
    assert people.group_asset_ids(source_group.group_id) == ["asset-shared"]

    original_refresh = FaceRepository.refresh_all_group_assets
    refresh_calls = 0

    def fail_first_refresh(repository: FaceRepository) -> None:
        nonlocal refresh_calls
        refresh_calls += 1
        if refresh_calls == 1:
            raise RuntimeError("injected assignment group refresh failure")
        original_refresh(repository)

    monkeypatch.setattr(
        FaceRepository,
        "refresh_all_group_assets",
        fail_first_refresh,
    )
    with pytest.raises(RuntimeError, match="assignment group refresh"):
        people.reassign_detection_identity(
            source_kind="pet",
            source_annotation_id="det-a",
            target_identity="person:person-a",
        )

    journal = RecognitionOperationJournal(
        ensure_work_dir(library_root) / "recognition" / "operations.db"
    )
    assert [operation.kind for operation in journal.unfinished()] == [
        "recognition_detection_assignment"
    ]
    assert people.group_asset_ids(target_group.group_id) == []
    assert people.group_asset_ids(source_group.group_id) == ["asset-shared"]
    monkeypatch.setattr(
        FaceRepository,
        "refresh_all_group_assets",
        original_refresh,
    )

    if recovery_owner == "people":
        assert people.reassign_detection_identity(
            source_kind="pet",
            source_annotation_id="det-a",
            target_identity="person:person-a",
        )
    else:
        PetIndexCoordinator(library_root)

    assert journal.unfinished() == ()
    assert people.group_asset_ids(target_group.group_id) == ["asset-shared"]
    assert people.group_asset_ids(source_group.group_id) == []


def test_cross_merge_retargets_existing_redirect_sources(tmp_path: Path) -> None:
    library_root = tmp_path / "Library"
    library_root.mkdir()
    get_global_repository(library_root).write_rows(
        [
            {"rel": "album/source-person.jpg", "id": "asset-source-person", "media_type": 0},
            {"rel": "album/source-pet.jpg", "id": "asset-source-pet", "media_type": 0},
            {"rel": "album/target-person.jpg", "id": "asset-target-person", "media_type": 0},
        ]
    )
    people_service = create_people_service(library_root)
    people_repository = people_service.repository()
    assert people_repository is not None
    people_repository.replace_all(
        [
            _face_record(
                face_id="face-a",
                asset_id="asset-source-person",
                asset_rel="album/source-person.jpg",
                person_id="person-a",
            ),
            _face_record(
                face_id="face-c",
                asset_id="asset-target-person",
                asset_rel="album/target-person.jpg",
                person_id="person-c",
            ),
        ],
        [
            _person_record(person_id="person-a", key_face_id="face-a", face_count=1, name="Alice"),
            _person_record(person_id="person-c", key_face_id="face-c", face_count=1, name="Casey"),
        ],
    )
    pet_service = create_pet_service(library_root)
    pet_repository = pet_service.repository()
    assert pet_repository is not None
    pet_detection = _pet_detection_record(
        detection_id="det-b",
        asset_id="asset-source-pet",
        asset_rel="album/source-pet.jpg",
        pet_id="pet-b",
    )
    pet_repository.replace_all(
        [pet_detection],
        [_pet_record(pet_id="pet-b", key_detection_id="det-b", detection_count=1, name="Miso")],
    )

    first = people_service.merge_identities("person:person-a", "pet:pet-b")
    second = people_service.merge_identities("pet:pet-b", "person:person-c")

    assert first is not None and first.merged is True
    assert second is not None and second.merged is True
    assert set(people_service.build_cluster_query("person-c").asset_ids) == {
        "asset-source-person",
        "asset-source-pet",
        "asset-target-person",
    }
    assert people_service.build_cluster_query("person-a").asset_ids == []
    assert pet_service.build_pet_query("pet-b").asset_ids == []


def test_person_merge_retargets_cross_merge_redirect_targets(tmp_path: Path) -> None:
    library_root = tmp_path / "Library"
    library_root.mkdir()
    get_global_repository(library_root).write_rows(
        [
            {"rel": "album/person-a.jpg", "id": "asset-person-a", "media_type": 0},
            {"rel": "album/person-b.jpg", "id": "asset-person-b", "media_type": 0},
            {"rel": "album/pet.jpg", "id": "asset-pet", "media_type": 0},
        ]
    )
    people_service = create_people_service(library_root)
    people_repository = people_service.repository()
    assert people_repository is not None
    people_repository.replace_all(
        [
            _face_record(
                face_id="face-a",
                asset_id="asset-person-a",
                asset_rel="album/person-a.jpg",
                person_id="person-a",
            ),
            _face_record(
                face_id="face-b",
                asset_id="asset-person-b",
                asset_rel="album/person-b.jpg",
                person_id="person-b",
            ),
        ],
        [
            _person_record(person_id="person-a", key_face_id="face-a", face_count=1, name="Alice"),
            _person_record(person_id="person-b", key_face_id="face-b", face_count=1, name="Bob"),
        ],
    )
    pet_service = create_pet_service(library_root)
    pet_repository = pet_service.repository()
    assert pet_repository is not None
    pet_detection = _pet_detection_record(
        detection_id="det-a",
        asset_id="asset-pet",
        asset_rel="album/pet.jpg",
        pet_id="pet-a",
    )
    pet_repository.replace_all(
        [pet_detection],
        [_pet_record(pet_id="pet-a", key_detection_id="det-a", detection_count=1, name="Miso")],
    )

    cross_merge = people_service.merge_identities("pet:pet-a", "person:person-a")
    same_kind_merge = people_service.merge_clusters("person-a", "person-b")

    assert cross_merge is not None and cross_merge.merged is True
    assert same_kind_merge is True
    assert set(people_service.build_cluster_query("person-b").asset_ids) == {
        "asset-person-a",
        "asset-person-b",
        "asset-pet",
    }
    assert people_service.build_cluster_query("person-a").asset_ids == []


def test_pet_merge_retargets_cross_merge_redirect_targets(tmp_path: Path) -> None:
    library_root = tmp_path / "Library"
    library_root.mkdir()
    get_global_repository(library_root).write_rows(
        [
            {"rel": "album/person.jpg", "id": "asset-person", "media_type": 0},
            {"rel": "album/pet-a.jpg", "id": "asset-pet-a", "media_type": 0},
            {"rel": "album/pet-b.jpg", "id": "asset-pet-b", "media_type": 0},
        ]
    )
    people_service = create_people_service(library_root)
    people_repository = people_service.repository()
    assert people_repository is not None
    people_repository.replace_all(
        [
            _face_record(
                face_id="face-a",
                asset_id="asset-person",
                asset_rel="album/person.jpg",
                person_id="person-a",
            )
        ],
        [_person_record(person_id="person-a", key_face_id="face-a", face_count=1, name="Alice")],
    )
    pet_service = create_pet_service(library_root)
    pet_repository = pet_service.repository()
    assert pet_repository is not None
    pet_a = _pet_detection_record(
        detection_id="det-a",
        asset_id="asset-pet-a",
        asset_rel="album/pet-a.jpg",
        pet_id="pet-a",
    )
    pet_b = _pet_detection_record(
        detection_id="det-b",
        asset_id="asset-pet-b",
        asset_rel="album/pet-b.jpg",
        pet_id="pet-b",
    )
    pet_repository.replace_all(
        [pet_a, pet_b],
        [
            _pet_record(pet_id="pet-a", key_detection_id="det-a", detection_count=1, name="Miso"),
            _pet_record(pet_id="pet-b", key_detection_id="det-b", detection_count=1, name="Nori"),
        ],
    )

    cross_merge = people_service.merge_identities("person:person-a", "pet:pet-a")
    same_kind_merge = pet_service.merge_pets("pet-a", "pet-b")

    assert cross_merge is not None and cross_merge.merged is True
    assert same_kind_merge.merged is True
    assert set(pet_service.build_pet_query("pet-b").asset_ids) == {
        "asset-person",
        "asset-pet-a",
        "asset-pet-b",
    }
    assert pet_service.build_pet_query("pet-a").asset_ids == []


def test_manual_cross_merge_rejects_hidden_state_mismatch(tmp_path: Path) -> None:
    library_root = tmp_path / "Library"
    library_root.mkdir()
    get_global_repository(library_root).write_rows(
        [
            {"rel": "album/person.jpg", "id": "asset-person", "media_type": 0},
            {"rel": "album/pet.jpg", "id": "asset-pet", "media_type": 0},
        ]
    )
    people_service = create_people_service(library_root)
    people_repository = people_service.repository()
    assert people_repository is not None
    people_repository.replace_all(
        [
            _face_record(
                face_id="face-a",
                asset_id="asset-person",
                asset_rel="album/person.jpg",
                person_id="person-a",
            )
        ],
        [_person_record(person_id="person-a", key_face_id="face-a", face_count=1, name="Alice")],
    )
    pet_service = create_pet_service(library_root)
    pet_repository = pet_service.repository()
    assert pet_repository is not None
    pet_detection = _pet_detection_record(
        detection_id="det-a",
        asset_id="asset-pet",
        asset_rel="album/pet.jpg",
        pet_id="pet-a",
    )
    pet_repository.replace_all(
        [pet_detection],
        [_pet_record(pet_id="pet-a", key_detection_id="det-a", detection_count=1, name="Miso")],
    )
    people_service.set_cluster_hidden("person-a", True)

    result = people_service.merge_identities("person:person-a", "pet:pet-a")

    assert result is None
    assert people_service.has_cluster("person-a") is True
    assert pet_service.has_pet("pet-a") is True
    assert people_repository.state_repository.get_identity_redirects() == []
    assert pet_service.set_pet_hidden("pet-a", True)
    assert people_service.merge_identities("person:person-a", "pet:pet-a").merged


def test_people_service_can_mark_retry_and_skipped(tmp_path: Path) -> None:
    library_root = tmp_path / "Library"
    library_root.mkdir()
    global_repo = get_global_repository(library_root)
    global_repo.write_rows(
        [{"rel": "album/a.jpg", "id": "asset-a", "media_type": 0, "face_status": "pending"}]
    )

    service = create_people_service(library_root)

    assert service.mark_asset_retry("asset-a") is True
    assert global_repo.get_rows_by_ids(["asset-a"])["asset-a"]["face_status"] == "retry"

    assert service.mark_asset_skipped("asset-a") is True
    assert global_repo.get_rows_by_ids(["asset-a"])["asset-a"]["face_status"] == "skipped"


def test_people_service_lists_asset_face_annotations_and_preserves_names(tmp_path: Path) -> None:
    library_root = tmp_path / "Library"
    library_root.mkdir()
    global_repo = get_global_repository(library_root)
    global_repo.write_rows(
        [{"rel": "album/a.jpg", "id": "asset-a", "media_type": 0, "face_status": "done"}]
    )

    service = create_people_service(library_root)
    repository = service.repository()
    assert repository is not None

    face = _face_record(
        face_id="face-a",
        asset_id="asset-a",
        asset_rel="album/a.jpg",
        person_id="person-a",
    )
    person = _person_record(person_id="person-a", key_face_id="face-a", face_count=1)
    repository.replace_all([face], [person])

    initial = service.list_asset_face_annotations("asset-a")
    assert len(initial) == 1
    assert initial[0].display_name is None
    assert initial[0].image_height == 300

    service.rename_cluster("person-a", "Alice")
    updated = service.list_asset_face_annotations("asset-a")
    assert updated[0].display_name == "Alice"


def test_add_manual_face_updates_cover_without_changing_ai_profile(tmp_path: Path) -> None:
    library_root = tmp_path / "Library"
    library_root.mkdir()
    _write_image(library_root, "album/a.jpg")
    get_global_repository(library_root).write_rows(
        [{"rel": "album/a.jpg", "id": "asset-a", "media_type": 0, "face_status": "done"}]
    )

    service = create_people_service(library_root)
    repository = service.repository()
    assert repository is not None
    auto_face = _face_record(
        face_id="face-a",
        asset_id="asset-a",
        asset_rel="album/a.jpg",
        person_id="person-a",
    )
    auto_person = _person_record(
        person_id="person-a",
        key_face_id="face-a",
        face_count=1,
        name="Alice",
    )
    repository.replace_all([auto_face], [auto_person])
    assert repository.state_repository is not None
    repository.state_repository.sync_scan_results([auto_person], [auto_face])

    result = service.add_manual_face(
        asset_id="asset-a",
        requested_box=(100, 80, 90, 90),
        name_or_none="Alice",
        person_id="person-a",
    )

    manual_faces = repository.state_repository.get_manual_faces()
    assert [face.face_id for face in manual_faces] == [result.face_id]
    runtime_faces = repository.get_all_faces()
    assert len(runtime_faces) == 1
    assert runtime_faces[0].face_id == auto_face.face_id
    assert runtime_faces[0].person_id == auto_face.person_id
    summaries = service.list_clusters()
    assert len(summaries) == 1
    assert summaries[0].face_count == 2
    assert summaries[0].thumbnail_path == (
        library_root / WORK_DIR_NAME / "faces" / manual_faces[0].thumbnail_path
    ).resolve()
    profiles = {profile.person_id: profile for profile in repository.state_repository.get_profiles()}
    assert profiles["person-a"].sample_count == 1
    assert profiles["person-a"].center_embedding.shape == (3,)
    assert repository.state_repository.get_face_key_map([auto_face.face_key]) == {
        auto_face.face_key: "person-a"
    }
    annotations = service.list_asset_face_annotations("asset-a")
    assert [annotation.is_manual for annotation in annotations] == [False, True]
    assert annotations[1].display_name == "Alice"
    assert (annotations[1].box_x, annotations[1].box_y, annotations[1].box_w, annotations[1].box_h) == (
        100,
        80,
        90,
        90,
    )


def test_add_manual_face_creates_manual_only_person(tmp_path: Path) -> None:
    library_root = tmp_path / "Library"
    library_root.mkdir()
    _write_image(library_root, "album/a.jpg")
    get_global_repository(library_root).write_rows(
        [{"rel": "album/a.jpg", "id": "asset-a", "media_type": 0, "face_status": "done"}]
    )

    service = create_people_service(library_root)
    result = service.add_manual_face(
        asset_id="asset-a",
        requested_box=(40, 50, 80, 80),
        name_or_none="Manual Person",
        person_id=None,
    )

    repository = service.repository()
    assert repository is not None
    summaries = service.list_clusters()
    assert len(summaries) == 1
    assert summaries[0].person_id == result.person_id
    assert summaries[0].name == "Manual Person"
    assert summaries[0].face_count == 1
    assert summaries[0].key_face_id == result.face_id
    assert service.build_cluster_query(result.person_id).asset_ids == ["asset-a"]
    assert repository.get_all_faces() == []
    profile = repository.state_repository.get_profiles()[0]
    assert profile.person_id == result.person_id
    assert profile.sample_count == 0
    assert profile.center_embedding.size == 0
    annotations = service.list_asset_face_annotations("asset-a")
    assert len(annotations) == 1
    assert annotations[0].is_manual is True
    assert annotations[0].display_name == "Manual Person"


def test_asset_face_annotations_skip_manual_person_redirected_to_pet(tmp_path: Path) -> None:
    library_root = tmp_path / "Library"
    library_root.mkdir()
    _write_image(library_root, "album/a.jpg")
    get_global_repository(library_root).write_rows(
        [{"rel": "album/a.jpg", "id": "asset-a", "media_type": 0, "face_status": "done"}]
    )

    people_service = create_people_service(library_root)
    result = people_service.add_manual_face(
        asset_id="asset-a",
        requested_box=(40, 50, 80, 80),
        name_or_none="Miso",
        person_id=None,
    )
    pet_service = create_pet_service(library_root)
    pet_repository = pet_service.repository()
    assert pet_repository is not None
    pet_repository.replace_all(
        [
            _pet_detection_record(
                detection_id="det-a",
                asset_id="asset-a",
                asset_rel="album/a.jpg",
                pet_id="pet-a",
            )
        ],
        [_pet_record(pet_id="pet-a", key_detection_id="det-a", detection_count=1, name="Miso")],
    )

    merge = people_service.merge_identities(f"person:{result.person_id}", "pet:pet-a")

    assert merge is not None and merge.merged is True
    annotations = people_service.list_asset_face_annotations("asset-a")
    assert len(annotations) == 1
    assert annotations[0].person_id == result.person_id
    assert annotations[0].canonical_identity_kind == "pet"
    assert annotations[0].canonical_identity_id == "pet-a"
    assert annotations[0].canonical_display_name == "Miso"


@pytest.mark.parametrize("operation", ["delete", "move"])
def test_edit_of_one_manual_face_preserves_remaining_person_state(tmp_path, operation):
    for asset in ("a", "b"):
        _write_image(tmp_path, f"{asset}.jpg")
    get_global_repository(tmp_path).write_rows([
        {"rel": f"{asset}.jpg", "id": asset, "media_type": 0} for asset in ("a", "b")
    ])
    people = create_people_service(tmp_path)
    first = people.add_manual_face(
        asset_id="a", requested_box=(40, 50, 80, 80), name_or_none="Alice", person_id=None,
    )
    remaining = people.add_manual_face(
        asset_id="b", requested_box=(40, 50, 80, 80), name_or_none=None, person_id=first.person_id,
    )
    other = people.add_manual_face(
        asset_id="b", requested_box=(200, 50, 80, 80), name_or_none="Bob", person_id=None,
    )
    group = people.create_group([first.person_id, other.person_id])
    assert group is not None
    assert people.set_cluster_cover(first.person_id, remaining.face_id)
    people.set_cluster_order([other.person_id, first.person_id])
    assert people.set_cluster_hidden(first.person_id, True)
    if operation == "delete":
        assert people.delete_face(first.face_id)
    else:
        assert people.move_face_to_person(first.face_id, other.person_id)
    people.shutdown()

    reopened = create_people_service(tmp_path)
    alice = next(s for s in reopened.list_clusters(include_hidden=True) if s.person_id == first.person_id)
    assert (alice.name, alice.is_hidden, alice.face_count) == ("Alice", True, 1)
    repo = reopened.repository()
    cover = repo.state_repository.get_person_cover(first.person_id)
    assert cover.face_id == remaining.face_id and cover.is_custom
    assert repo.state_repository.get_person_order_map([first.person_id, other.person_id]) == {
        other.person_id: 0, first.person_id: 1,
    }
    assert set(repo.get_group(group.group_id).member_person_ids) == {first.person_id, other.person_id}
    assert repo.get_common_asset_ids_for_group(group.group_id) == ["b"]


def test_merge_manual_only_people_keeps_profiles_embedding_free(tmp_path: Path) -> None:
    library_root = tmp_path / "Library"
    library_root.mkdir()
    _write_image(library_root, "album/a.jpg")
    _write_image(library_root, "album/b.jpg")
    get_global_repository(library_root).write_rows(
        [
            {"rel": "album/a.jpg", "id": "asset-a", "media_type": 0, "face_status": "done"},
            {"rel": "album/b.jpg", "id": "asset-b", "media_type": 0, "face_status": "done"},
        ]
    )

    service = create_people_service(library_root)
    source = service.add_manual_face(
        asset_id="asset-a",
        requested_box=(40, 50, 80, 80),
        name_or_none="Source",
        person_id=None,
    )
    target = service.add_manual_face(
        asset_id="asset-b",
        requested_box=(60, 70, 80, 80),
        name_or_none="Target",
        person_id=None,
    )

    assert service.merge_clusters(source.person_id, target.person_id) is True

    repository = service.repository()
    assert repository is not None
    summaries = service.list_clusters()
    assert len(summaries) == 1
    assert summaries[0].person_id == target.person_id
    assert summaries[0].name == "Target"
    assert summaries[0].face_count == 2
    assert service.build_cluster_query(target.person_id).asset_ids == ["asset-b", "asset-a"]
    assert repository.get_all_faces() == []
    profiles = {profile.person_id: profile for profile in repository.state_repository.get_profiles()}
    assert set(profiles) == {target.person_id}
    assert profiles[target.person_id].sample_count == 0
    assert profiles[target.person_id].center_embedding.size == 0
    assert {
        face.person_id for face in repository.state_repository.get_manual_faces()
    } == {target.person_id}


def test_merge_manual_person_into_auto_person_preserves_auto_profile_decision(
    tmp_path: Path,
) -> None:
    library_root = tmp_path / "Library"
    library_root.mkdir()
    _write_image(library_root, "album/auto.jpg")
    _write_image(library_root, "album/manual.jpg")
    get_global_repository(library_root).write_rows(
        [
            {"rel": "album/auto.jpg", "id": "asset-auto", "media_type": 0, "face_status": "done"},
            {"rel": "album/manual.jpg", "id": "asset-manual", "media_type": 0, "face_status": "done"},
        ]
    )

    service = create_people_service(library_root)
    repository = service.repository()
    assert repository is not None
    auto_face = _face_record(
        face_id="face-auto",
        asset_id="asset-auto",
        asset_rel="album/auto.jpg",
        person_id="person-auto",
    )
    auto_person = _person_record(
        person_id="person-auto",
        key_face_id="face-auto",
        face_count=1,
        name="Auto",
    )
    repository.replace_all([auto_face], [auto_person])
    assert repository.state_repository is not None
    repository.state_repository.sync_scan_results([auto_person], [auto_face])
    manual = service.add_manual_face(
        asset_id="asset-manual",
        requested_box=(60, 70, 80, 80),
        name_or_none="Manual",
        person_id=None,
    )

    assert service.merge_clusters(manual.person_id, "person-auto") is True

    summaries = service.list_clusters()
    assert len(summaries) == 1
    assert summaries[0].person_id == "person-auto"
    assert summaries[0].face_count == 2
    assert service.build_cluster_query("person-auto").asset_ids == [
        "asset-manual",
        "asset-auto",
    ]
    profiles = {profile.person_id: profile for profile in repository.state_repository.get_profiles()}
    assert set(profiles) == {"person-auto"}
    assert profiles["person-auto"].sample_count == 1
    assert profiles["person-auto"].center_embedding.shape == (3,)
    assert repository.state_repository.get_face_key_map([auto_face.face_key]) == {
        auto_face.face_key: "person-auto"
    }


def test_people_service_lists_person_name_suggestions_for_named_people_only(tmp_path: Path) -> None:
    library_root = tmp_path / "Library"
    library_root.mkdir()
    global_repo = get_global_repository(library_root)
    global_repo.write_rows(
        [
            {"rel": "album/a.jpg", "id": "asset-a", "media_type": 0, "face_status": "done"},
            {"rel": "album/b.jpg", "id": "asset-b", "media_type": 0, "face_status": "done"},
        ]
    )

    service = create_people_service(library_root)
    repository = service.repository()
    assert repository is not None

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
        _person_record(person_id="person-b", key_face_id="face-b", face_count=1, name=None),
    ]
    repository.replace_all(faces, persons)

    suggestions = service.list_person_name_suggestions()

    assert [(summary.person_id, summary.name) for summary in suggestions] == [("person-a", "Alice")]


def test_people_service_dashboard_stays_stable_until_face_scan_session_commits(tmp_path: Path) -> None:
    library_root = tmp_path / "Library"
    library_root.mkdir()

    global_repo = get_global_repository(library_root)
    global_repo.write_rows(
        [
            {"rel": "album/shared.jpg", "id": "asset-shared", "media_type": 0, "face_status": "done"},
            {
                "rel": "album/new-shared.jpg",
                "id": "asset-new-shared",
                "media_type": 0,
                "face_status": "pending",
            },
        ]
    )

    service = create_people_service(library_root)
    repository = service.repository()
    assert repository is not None

    embedding_a = np.asarray([1.0, 0.0, 0.0], dtype=np.float32)
    embedding_b = np.asarray([0.0, 1.0, 0.0], dtype=np.float32)
    initial_faces = [
        _face_record_with_embedding(
            face_id="face-a-shared",
            face_key="face-key-a-shared",
            asset_id="asset-shared",
            asset_rel="album/shared.jpg",
            person_id="person-a",
            embedding=embedding_a,
        ),
        _face_record_with_embedding(
            face_id="face-b-shared",
            face_key="face-key-b-shared",
            asset_id="asset-shared",
            asset_rel="album/shared.jpg",
            person_id="person-b",
            embedding=embedding_b,
        ),
    ]
    initial_persons = [
        _person_record_with_embedding(
            person_id="person-a",
            key_face_id="face-a-shared",
            face_count=1,
            name="Alice",
            embedding=embedding_a,
        ),
        _person_record_with_embedding(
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
    group = service.create_group(["person-a", "person-b"])
    assert group is not None

    session = FaceScanSession()
    session.stage_detection_results(
        [
            DetectedAssetFaces(
                asset_id="asset-new-shared",
                asset_rel="album/new-shared.jpg",
                faces=[
                    _face_record_with_embedding(
                        face_id="face-a-new-shared",
                        face_key="face-key-a-new-shared",
                        asset_id="asset-new-shared",
                        asset_rel="album/new-shared.jpg",
                        person_id=None,
                        embedding=np.asarray([0.98, 0.02, 0.0], dtype=np.float32),
                    ),
                    _face_record_with_embedding(
                        face_id="face-b-new-shared",
                        face_key="face-key-b-new-shared",
                        asset_id="asset-new-shared",
                        asset_rel="album/new-shared.jpg",
                        person_id=None,
                        embedding=np.asarray([0.02, 0.98, 0.0], dtype=np.float32),
                    ),
                ],
            )
        ]
    )

    summaries_before, groups_before, pending_before = service.load_dashboard()
    assert [summary.person_id for summary in summaries_before] == ["person-a", "person-b"]
    assert groups_before[0].group_id == group.group_id
    assert groups_before[0].asset_count == 1
    assert pending_before == 1

    session.commit(repository, distance_threshold=0.6, min_samples=2)
    global_repo.update_face_status("asset-new-shared", "done")

    summaries_after, groups_after, pending_after = service.load_dashboard()
    assert [summary.person_id for summary in summaries_after] == ["person-a", "person-b"]
    assert groups_after[0].group_id == group.group_id
    assert groups_after[0].asset_count == 2
    assert pending_after == 0


def test_people_service_face_mutation_methods_delegate_to_coordinator(tmp_path: Path) -> None:
    coordinator = Mock(
        delete_face=Mock(return_value=object()),
        move_face_to_person=Mock(return_value=object()),
        move_face_to_new_person=Mock(return_value=object()),
    )
    service = PeopleService(tmp_path, coordinator=coordinator)

    with patch("iPhoto.people.service.uuid.uuid4", return_value=SimpleNamespace(hex="person-new")):
        assert service.delete_face("face-1") is True
        assert service.move_face_to_person("face-1", "person-b") is True
        assert service.move_face_to_new_person("face-1", "Alice 2") == "person-new"

    coordinator.delete_face.assert_called_once_with("face-1")
    coordinator.move_face_to_person.assert_called_once_with("face-1", "person-b")
    coordinator.move_face_to_new_person.assert_called_once_with("face-1", "person-new", "Alice 2")


def test_resolve_cluster_cover_face_returns_matching_face_id(tmp_path: Path) -> None:
    service = PeopleService(tmp_path)

    with patch.object(
        service,
        "list_asset_face_annotations",
        return_value=[
            AssetFaceAnnotation(
                face_id="face-other",
                person_id="person-b",
                display_name="Bob",
                box_x=0,
                box_y=0,
                box_w=10,
                box_h=10,
                image_width=100,
                image_height=100,
            ),
            AssetFaceAnnotation(
                face_id="face-match",
                person_id="person-a",
                display_name="Alice",
                box_x=0,
                box_y=0,
                box_w=10,
                box_h=10,
                image_width=100,
                image_height=100,
            ),
        ],
    ):
        assert service.resolve_cluster_cover_face("person-a", "asset-1") == "face-match"
        assert service.resolve_cluster_cover_face("person-c", "asset-1") is None


def test_resolve_group_cover_asset_validates_group_membership(tmp_path: Path) -> None:
    service = PeopleService(tmp_path)

    with patch.object(service, "group_asset_ids", return_value=["asset-1", "asset-2"]):
        assert service.resolve_group_cover_asset("group-a", "asset-1") == "asset-1"
        assert service.resolve_group_cover_asset("group-a", "asset-3") is None


def test_face_scan_worker_enqueue_rows_skips_done_assets(tmp_path: Path) -> None:
    worker = FaceScanWorker(tmp_path)

    worker.enqueue_rows(
        [
            {"id": "asset-done", "media_type": 0, "face_status": "done"},
            {"id": "asset-pending", "media_type": 0, "face_status": "pending"},
            {"id": "asset-retry", "media_type": 0, "face_status": "retry"},
            {"id": "asset-video", "media_type": 1, "face_status": "pending"},
        ]
    )

    batch = worker._next_batch()

    assert [row["id"] for row in batch] == ["asset-pending", "asset-retry"]


def test_people_index_coordinator_commits_realtime_dashboard_snapshot(tmp_path: Path) -> None:
    library_root = tmp_path / "Library"
    library_root.mkdir()

    global_repo = get_global_repository(library_root)
    global_repo.write_rows(
        [
            {"rel": "album/shared.jpg", "id": "asset-shared", "media_type": 0, "face_status": "done"},
            {"rel": "album/new.jpg", "id": "asset-new", "media_type": 0, "face_status": "pending"},
        ]
    )

    service = create_people_service(library_root)
    repository = service.repository()
    assert repository is not None

    embedding_a = np.asarray([1.0, 0.0, 0.0], dtype=np.float32)
    embedding_b = np.asarray([0.0, 1.0, 0.0], dtype=np.float32)
    initial_faces = [
        _face_record_with_embedding(
            face_id="face-a-shared",
            face_key="face-key-a-shared",
            asset_id="asset-shared",
            asset_rel="album/shared.jpg",
            person_id="person-a",
            embedding=embedding_a,
        ),
        _face_record_with_embedding(
            face_id="face-b-shared",
            face_key="face-key-b-shared",
            asset_id="asset-shared",
            asset_rel="album/shared.jpg",
            person_id="person-b",
            embedding=embedding_b,
        ),
    ]
    initial_persons = [
        _person_record_with_embedding(
            person_id="person-a",
            key_face_id="face-a-shared",
            face_count=1,
            name="Alice",
            embedding=embedding_a,
        ),
        _person_record_with_embedding(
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
    group = service.create_group(["person-a", "person-b"])
    assert group is not None

    coordinator = get_people_index_coordinator(
        library_root,
        asset_repository=create_people_asset_repository(library_root),
    )
    event = coordinator.submit_detected_batch(
        [
            DetectedAssetFaces(
                asset_id="asset-new",
                asset_rel="album/new.jpg",
                faces=[
                    _face_record_with_embedding(
                        face_id="face-a-new",
                        face_key="face-key-a-new",
                        asset_id="asset-new",
                        asset_rel="album/new.jpg",
                        person_id=None,
                        embedding=np.asarray([0.98, 0.02, 0.0], dtype=np.float32),
                    ),
                    _face_record_with_embedding(
                        face_id="face-b-new",
                        face_key="face-key-b-new",
                        asset_id="asset-new",
                        asset_rel="album/new.jpg",
                        person_id=None,
                        embedding=np.asarray([0.02, 0.98, 0.0], dtype=np.float32),
                    ),
                ],
            )
        ],
        distance_threshold=0.6,
        min_samples=2,
    )

    assert event is not None
    assert event.changed_asset_ids == ("asset-new",)
    assert event.changed_group_ids == (group.group_id,)
    assert global_repo.get_rows_by_ids(["asset-new"])["asset-new"]["face_status"] == "done"

    summaries, groups, pending = service.load_dashboard()
    assert [summary.person_id for summary in summaries] == ["person-a", "person-b"]
    assert groups[0].group_id == group.group_id
    assert groups[0].asset_count == 2
    assert pending == 0


def test_face_scan_worker_skips_commit_when_cancelled_mid_batch(tmp_path: Path) -> None:
    global_repo = get_global_repository(tmp_path)
    global_repo.write_rows(
        [
            {"rel": "album/a.jpg", "id": "asset-a", "media_type": 0, "face_status": "pending"},
        ]
    )
    worker = FaceScanWorker(tmp_path)
    coordinator = Mock()

    def _detect_faces_for_rows(*_args, **_kwargs):
        worker.cancel()
        return [
            DetectedAssetFaces(
                asset_id="asset-a",
                asset_rel="album/a.jpg",
                faces=[],
            )
        ]

    pipeline = SimpleNamespace(
        detect_faces_for_rows=_detect_faces_for_rows,
        distance_threshold=0.6,
        min_samples=2,
    )

    committed = worker._process_batch(
        [{"id": "asset-a", "rel": "album/a.jpg", "media_type": 0, "face_status": "pending"}],
        coordinator,
        pipeline,
        tmp_path / "thumbs",
    )

    assert committed is False
    coordinator.submit_detected_batch.assert_not_called()
    assert global_repo.get_rows_by_ids(["asset-a"])["asset-a"]["face_status"] == "pending"


@pytest.mark.parametrize("reason", ["runtime", "incomplete", "invalid_override"])
def test_face_scan_availability_error_preserves_all_pending_rows(
    tmp_path, monkeypatch, reason, stub_face_model_root
):
    repository = get_global_repository(tmp_path)
    repository.write_rows(
        [
            {"rel": "album/a.jpg", "id": "asset-a", "media_type": 0, "face_status": "pending"},
            {"rel": "album/b.jpg", "id": "asset-b", "media_type": 0, "face_status": "retry"},
        ]
    )
    worker = FaceScanWorker(tmp_path)
    failures = []
    statuses = []
    worker.modelUnavailable.connect(failures.append)
    worker.statusChanged.connect(statuses.append)
    monkeypatch.delenv("IPHOTO_FACE_MODEL_DIR", raising=False)
    if reason == "invalid_override":
        monkeypatch.setenv("IPHOTO_FACE_MODEL_DIR", str(tmp_path / "operator-models"))
    error = (
        FaceRuntimeUnavailableError("missing optional dependency")
        if reason == "runtime"
        else FaceModelUnavailableError("incomplete model", "incomplete")
    )
    with patch.object(worker, "_process_batch", side_effect=error) as process_batch:
        worker.run()

    process_batch.assert_called_once()
    rows = repository.get_rows_by_ids(["asset-a", "asset-b"])
    assert rows["asset-a"]["face_status"] == "pending"
    assert rows["asset-b"]["face_status"] == "retry"
    assert failures == ([] if reason == "runtime" else [reason])
    if reason == "invalid_override":
        assert statuses[-1].code == FaceScanStatusCode.INVALID_MODEL_OVERRIDE
        assert "operator-models" in statuses[-1].reason
        assert "IPHOTO_FACE_MODEL_DIR" in statuses[-1].reason


def test_face_scan_worker_marks_retry_error_failed_on_second_attempt(tmp_path: Path) -> None:
    global_repo = get_global_repository(tmp_path)
    global_repo.write_rows(
        [
            {"rel": "album/a.jpg", "id": "asset-a", "media_type": 0, "face_status": "retry"},
            {"rel": "album/copy.jpg", "id": "asset-a", "media_type": 0, "face_status": "done"},
        ]
    )
    worker = FaceScanWorker(tmp_path)
    messages: list[FaceScanStatus] = []
    worker.statusChanged.connect(messages.append)
    coordinator = worker._people_service.coordinator
    assert coordinator is not None
    pipeline = SimpleNamespace(
        detect_faces_for_rows=Mock(
            return_value=[
                DetectedAssetFaces(
                    asset_id="asset-a",
                    asset_rel="album/a.jpg",
                    faces=[],
                    error="image decode failed",
                )
            ]
        ),
        distance_threshold=0.6,
        min_samples=2,
    )

    committed = worker._process_batch(
        [{"id": "asset-a", "rel": "album/a.jpg", "media_type": 0, "face_status": "retry"}],
        coordinator,
        pipeline,
        tmp_path / "thumbs",
    )

    assert committed is False
    rows = global_repo.get_rows_by_rels(["album/a.jpg", "album/copy.jpg"])
    assert rows["album/a.jpg"]["face_status"] == "failed"
    assert rows["album/copy.jpg"]["face_status"] == "done"
    assert messages == [FaceScanStatus(FaceScanStatusCode.ASSET_FAILED)]
    assert coordinator._journal.unfinished() == ()


def test_face_scan_failures_cannot_consume_retry_from_stale_attempt(tmp_path: Path) -> None:
    store = get_global_repository(tmp_path)
    store.write_rows([{"rel": "a.jpg", "id": "a", "media_type": 0, "face_status": "pending"}])
    service = create_people_service(tmp_path)
    try:
        coordinator = service.coordinator
        assert coordinator is not None
        failure = DetectedAssetFaces("a", "a.jpg", [], error="decode failed")
        for _ in range(2):
            coordinator.submit_detected_batch(
                [failure], distance_threshold=0.6, min_samples=2,
                attempted_statuses={"a.jpg": "pending"},
            )
        assert store.get_rows_by_rels(["a.jpg"])["a.jpg"]["face_status"] == "retry"

        coordinator.submit_detected_batch(
            [failure], distance_threshold=0.6, min_samples=2,
            attempted_statuses={"a.jpg": "retry"},
        )
        assert store.get_rows_by_rels(["a.jpg"])["a.jpg"]["face_status"] == "failed"
    finally:
        service.shutdown()


@pytest.mark.parametrize("commit_snapshot", [False, True])
def test_people_scan_recovers_failed_status_bookkeeping(tmp_path: Path, commit_snapshot: bool) -> None:
    store = get_global_repository(tmp_path)
    store.write_rows([
        {"rel": "broken.jpg", "id": "broken", "media_type": 0, "face_status": "retry"},
        {"rel": "good.jpg", "id": "good", "media_type": 0, "face_status": "pending"},
    ])
    service = create_people_service(tmp_path)
    try:
        coordinator = service.coordinator
        assert coordinator is not None
        detected = [DetectedAssetFaces("broken", "broken.jpg", [], error="decode failed")]
        if commit_snapshot:
            detected.append(DetectedAssetFaces("good", "good.jpg", []))
        error_type = PeopleSnapshotCommittedError if commit_snapshot else RuntimeError
        with patch.object(store, "update_face_statuses", side_effect=RuntimeError("locked")):
            with pytest.raises(error_type):
                coordinator.submit_detected_batch(
                    detected, distance_threshold=0.6, min_samples=2,
                    attempted_statuses={"broken.jpg": "retry", "good.jpg": "pending"},
                )
        interrupted = coordinator._journal.unfinished_head()
        assert interrupted is not None
        assert interrupted.payload["failed_asset_ids"] == ["broken"]
        assert coordinator._journal.recover_pending()
        assert coordinator._journal.unfinished() == ()
        rows = store.get_rows_by_rels(["broken.jpg", "good.jpg"])
        assert rows["broken.jpg"]["face_status"] == "failed"
        assert rows["good.jpg"]["face_status"] == ("done" if commit_snapshot else "pending")
    finally:
        service.shutdown()


def test_face_pipeline_suppresses_missing_file_after_cancellation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    pipeline = FaceClusterPipeline(model_root=tmp_path / "models")
    monkeypatch.setattr(
        pipeline,
        "_ensure_face_analysis",
        lambda: SimpleNamespace(get=Mock(return_value=[])),
    )
    cancel_checks = 0

    def is_cancelled() -> bool:
        nonlocal cancel_checks
        cancel_checks += 1
        return cancel_checks >= 2

    with caplog.at_level(logging.ERROR, logger="iPhoto.people.pipeline"):
        results = pipeline.detect_faces_for_rows(
            [{"id": "asset-a", "rel": "album/missing.jpg"}],
            library_root=tmp_path,
            thumbnail_dir=tmp_path / "thumbs",
            is_cancelled=is_cancelled,
        )

    assert results == []
    assert "Face detection failed" not in caplog.text


def test_face_scan_worker_logs_asset_retry_reason(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    global_repo = get_global_repository(tmp_path)
    global_repo.write_rows(
        [
            {"rel": "album/a.jpg", "id": "asset-a", "media_type": 0, "face_status": "pending"},
        ]
    )
    worker = FaceScanWorker(tmp_path)
    coordinator = Mock(submit_detected_batch=Mock(return_value=None))
    pipeline = SimpleNamespace(
        detect_faces_for_rows=Mock(
            return_value=[
                DetectedAssetFaces(
                    asset_id="asset-a",
                    asset_rel="album/a.jpg",
                    faces=[],
                    error="name 'Literal' is not defined",
                )
            ]
        ),
        distance_threshold=0.6,
        min_samples=2,
    )

    with caplog.at_level("WARNING", logger="iPhoto"):
        worker._process_batch(
            [{"id": "asset-a", "rel": "album/a.jpg", "media_type": 0, "face_status": "pending"}],
            coordinator,
            pipeline,
            tmp_path / "thumbs",
        )

    assert "Face scan failed for asset asset-a (album/a.jpg): name 'Literal' is not defined" in caplog.text


def test_people_index_coordinator_retries_done_status_bookkeeping(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    library_root = tmp_path / "Library"
    library_root.mkdir()

    coordinator = get_people_index_coordinator(
        library_root,
        asset_repository=create_people_asset_repository(library_root),
    )
    calls: list[tuple[tuple[str, ...], str]] = []

    class FlakyStore:
        def update_face_statuses(self, asset_ids, status: str) -> None:
            calls.append((tuple(asset_ids), status))
            if status == "done" and len(calls) == 1:
                raise RuntimeError("temporary lock")

    coordinator.set_asset_repository(FlakyStore())
    event = coordinator.submit_detected_batch(
        [
            DetectedAssetFaces(
                asset_id="asset-a",
                asset_rel="album/a.jpg",
                faces=[],
            )
        ],
        distance_threshold=0.6,
        min_samples=2,
    )

    assert event is not None
    assert calls == [
        (("asset-a",), "done"),
        (("asset-a",), "done"),
    ]


def test_people_index_coordinator_preserves_committed_snapshot_when_done_status_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    library_root = tmp_path / "Library"
    library_root.mkdir()

    global_repo = get_global_repository(library_root)
    global_repo.write_rows(
        [
            {"rel": "album/shared.jpg", "id": "asset-shared", "media_type": 0, "face_status": "done"},
            {"rel": "album/new.jpg", "id": "asset-new", "media_type": 0, "face_status": "pending"},
        ]
    )

    service = create_people_service(library_root)
    repository = service.repository()
    assert repository is not None

    embedding = np.asarray([1.0, 0.0, 0.0], dtype=np.float32)
    repository.replace_all(
        [
            _face_record_with_embedding(
                face_id="face-a-shared",
                face_key="face-key-a-shared",
                asset_id="asset-shared",
                asset_rel="album/shared.jpg",
                person_id="person-a",
                embedding=embedding,
            ),
        ],
        [
            _person_record_with_embedding(
                person_id="person-a",
                key_face_id="face-a-shared",
                face_count=1,
                name="Alice",
                embedding=embedding,
            )
        ],
    )

    original_update_face_statuses = global_repo.update_face_statuses
    call_count = {"value": 0}

    def fail_done_status_once(asset_ids: list[str], status: str) -> None:
        call_count["value"] += 1
        if status == "done":
            raise RuntimeError("done status locked")
        original_update_face_statuses(asset_ids, status)

    monkeypatch.setattr(global_repo, "update_face_statuses", fail_done_status_once)

    coordinator = get_people_index_coordinator(
        library_root,
        asset_repository=create_people_asset_repository(library_root),
    )
    with pytest.raises(
        PeopleSnapshotCommittedError,
        match="Face scan committed, but updating scan bookkeeping failed.",
    ):
        coordinator.submit_detected_batch(
            [
                DetectedAssetFaces(
                    asset_id="asset-new",
                    asset_rel="album/new.jpg",
                    faces=[
                        _face_record_with_embedding(
                            face_id="face-a-new",
                            face_key="face-key-a-new",
                            asset_id="asset-new",
                            asset_rel="album/new.jpg",
                            person_id=None,
                            embedding=np.asarray([0.99, 0.01, 0.0], dtype=np.float32),
                        ),
                    ],
                )
            ],
            distance_threshold=0.6,
            min_samples=1,
        )

    assert sorted(face.asset_id for face in repository.get_all_faces()) == [
        "asset-new",
        "asset-shared",
    ]
    summaries = service.list_clusters(include_candidates=True)
    assert len(summaries) == 1
    assert summaries[0].face_count == 2
    query = service.build_cluster_query(summaries[0].person_id)
    assert query.asset_ids == ["asset-new", "asset-shared"]
    assert global_repo.get_rows_by_ids(["asset-new"])["asset-new"]["face_status"] == "pending"
    assert call_count["value"] == 3

    # This runtime marker is synced, but the journal still owes bookkeeping and
    # event delivery. Age it beyond the history limit while recovery is blocked.
    from iPhoto.people import face_repository

    monkeypatch.setattr(face_repository, "_RUNTIME_COMMIT_HISTORY_LIMIT", 1)
    pending = coordinator._journal.unfinished_head()
    marker = repository.get_runtime_commit(pending.operation_id)
    assert marker["state_synced"]
    assert marker["changed_asset_ids"] == ["asset-new", "asset-shared"]
    assert set(marker["changed_person_ids"]) == {"person-a", summaries[0].person_id}
    repository.record_runtime_commit("newer", {"operation_kind": "people_scan_commit"}, state_synced=True)
    restarted = get_people_index_coordinator(
        library_root, asset_repository=create_people_asset_repository(library_root)
    )
    assert restarted._journal.recovery_pending
    assert repository.get_runtime_commit(pending.operation_id) == marker

    monkeypatch.setattr(global_repo, "update_face_statuses", original_update_face_statuses)
    recovered = get_people_index_coordinator(
        library_root, asset_repository=create_people_asset_repository(library_root)
    )
    assert recovered._journal.unfinished() == ()
    assert global_repo.get_rows_by_ids(["asset-new"])["asset-new"]["face_status"] == "done"
    assert repository.get_runtime_commit(pending.operation_id) is None
    assert repository.get_runtime_commit("newer") is not None


@pytest.mark.parametrize("dispatch", ["live", "recovered", "legacy-recovered"])
def test_people_scan_refreshes_annotations_for_faces_reclustered_outside_the_batch(
    tmp_path: Path, qapp, dispatch: str,
) -> None:
    store = get_global_repository(tmp_path)
    store.write_rows([
        {"rel": "existing.jpg", "id": "existing", "media_type": 0, "face_status": "done"},
        {"rel": "other.jpg", "id": "other", "media_type": 0, "face_status": "done"},
        {"rel": "new.jpg", "id": "new", "media_type": 0, "face_status": "pending"},
    ])
    people = create_people_service(tmp_path)
    pets = create_pet_service(tmp_path)
    try:
        repository = people.repository()
        coordinator = people.coordinator
        assert repository is not None and coordinator is not None

        def unassigned_face(asset_id: str, embedding: list[float]) -> FaceRecord:
            return _face_record_with_embedding(
                face_id=asset_id,
                face_key=f"key-{asset_id}",
                asset_id=asset_id,
                asset_rel=f"{asset_id}.jpg",
                person_id=None,
                embedding=np.asarray(embedding, dtype=np.float32),
            )

        repository.replace_all([
            unassigned_face("existing", [1.0, 0.0]),
            unassigned_face("other", [0.0, 1.0]),
        ], [])
        query = RecognitionQueryService(tmp_path, people_service=people, pet_service=pets)
        assert query.load_asset_annotations("existing").faces[0].canonical_identity_id is None
        unchanged = query.load_asset_annotations("other")
        events = []
        coordinator.snapshotCommitted.connect(events.append)
        coordinator.snapshotCommitted.connect(lambda event: query.invalidate(event.changed_asset_ids))

        detected = [DetectedAssetFaces("new", "new.jpg", [unassigned_face("new", [1.0, 0.0])])]
        options = dict(distance_threshold=0.6, min_samples=2)
        if dispatch == "live":
            assert coordinator.submit_detected_batch(detected, **options) is not None
        else:
            with patch.object(store, "update_face_statuses", side_effect=RuntimeError("locked")):
                with pytest.raises(PeopleSnapshotCommittedError):
                    coordinator.submit_detected_batch(detected, **options)
            pending = coordinator._journal.unfinished_head()
            assert pending is not None
            if dispatch == "legacy-recovered":
                marker = repository.get_runtime_commit(pending.operation_id)
                assert marker is not None
                marker.pop("scan_changes_complete")
                marker["changed_asset_ids"] = ["new"]
                repository.record_runtime_commit(pending.operation_id, marker, state_synced=True)
            assert coordinator._journal.recover_pending()

        qapp.processEvents()
        assert len(events) == 1
        expected_assets = {"existing", "new"}
        if dispatch == "legacy-recovered":
            expected_assets.add("other")
        else:
            assert query.load_asset_annotations("other") is unchanged
        assert set(events[0].changed_asset_ids) == expected_assets
        assigned = query.load_asset_annotations("existing").faces[0].canonical_identity_id
        assert assigned is not None
        assert events[0].changed_person_ids == (assigned,)
    finally:
        pets.shutdown()
        people.shutdown()


def test_face_scan_worker_keeps_done_when_runtime_history_pruning_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    stub_face_model_root: Path,
) -> None:
    global_repo = get_global_repository(tmp_path)
    global_repo.write_rows([
        {"rel": "album/a.jpg", "id": "asset-a", "media_type": 0, "face_status": "pending"},
    ])
    service = create_people_service(tmp_path)
    try:
        coordinator = service.coordinator
        assert coordinator is not None
        prune = Mock(side_effect=sqlite3.OperationalError("database is locked"))
        monkeypatch.setattr(FaceRepository, "prune_synced_runtime_commits", prune)
        pipeline = SimpleNamespace(
            distance_threshold=0.6,
            min_samples=2,
            detect_faces_for_rows=Mock(return_value=[
                DetectedAssetFaces(asset_id="asset-a", asset_rel="album/a.jpg", faces=[]),
            ]),
        )
        monkeypatch.setattr(
            "iPhoto.library.workers.face_scan_worker.FaceClusterPipeline",
            lambda **_kwargs: pipeline,
        )
        worker = FaceScanWorker(tmp_path, people_service=service)
        worker.finish_input()

        worker.run()

        assert global_repo.get_rows_by_ids(["asset-a"])["asset-a"]["face_status"] == "done"
        assert not coordinator.recovery_pending
        prune.assert_called_once()
        assert "Could not prune finalized People runtime commits" in caplog.text
    finally:
        service.shutdown()


def test_face_scan_worker_does_not_mark_retry_after_committed_snapshot_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    stub_face_model_root: Path,
) -> None:
    global_repo = get_global_repository(tmp_path)
    global_repo.write_rows(
        [
            {"rel": "album/a.jpg", "id": "asset-a", "media_type": 0, "face_status": "pending"},
        ]
    )
    people_service_with_failing_coordinator = create_people_service(
        tmp_path,
        coordinator=Mock(
            submit_detected_batch=Mock(
                side_effect=PeopleSnapshotCommittedError(
                    "Face scan committed, but updating scan bookkeeping failed."
                )
            )
        ),
    )
    worker = FaceScanWorker(tmp_path, people_service=people_service_with_failing_coordinator)
    worker.finish_input()
    messages: list[FaceScanStatus] = []
    worker.statusChanged.connect(messages.append)

    monkeypatch.setattr(
        "iPhoto.library.workers.face_scan_worker.face_library_paths",
        lambda _root: SimpleNamespace(
            model_dir=tmp_path / "models",
            thumbnail_dir=tmp_path / "thumbs",
        ),
    )

    class FakePipeline:
        distance_threshold = 0.6
        min_samples = 2

        def __init__(self, *, model_root: Path) -> None:
            self.model_root = model_root

        def detect_faces_for_rows(self, batch: list[dict], **_kwargs):
            return [
                DetectedAssetFaces(
                    asset_id=str(batch[0]["id"]),
                    asset_rel=str(batch[0]["rel"]),
                    faces=[],
                )
            ]

    monkeypatch.setattr(
        "iPhoto.library.workers.face_scan_worker.FaceClusterPipeline",
        FakePipeline,
    )
    worker.run()

    assert global_repo.get_rows_by_ids(["asset-a"])["asset-a"]["face_status"] == "pending"
    assert messages[-1] == FaceScanStatus(
        FaceScanStatusCode.PAUSED, "Face scan committed, but updating scan bookkeeping failed."
    )


def test_face_scan_worker_reports_unexpected_batch_error_reason(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    stub_face_model_root: Path,
) -> None:
    global_repo = get_global_repository(tmp_path)
    global_repo.write_rows(
        [
            {"rel": "album/a.jpg", "id": "asset-a", "media_type": 0, "face_status": "pending"},
        ]
    )
    worker = FaceScanWorker(tmp_path)
    worker.finish_input()
    messages: list[FaceScanStatus] = []
    worker.statusChanged.connect(messages.append)

    monkeypatch.setattr(
        "iPhoto.library.workers.face_scan_worker.face_library_paths",
        lambda _root: SimpleNamespace(
            model_dir=tmp_path / "models",
            thumbnail_dir=tmp_path / "thumbs",
        ),
    )

    class FakePipeline:
        distance_threshold = 0.6
        min_samples = 2

        def __init__(self, *, model_root: Path) -> None:
            self.model_root = model_root

        def detect_faces_for_rows(self, *_args, **_kwargs):
            raise ValueError("compiled dependency missing")

    monkeypatch.setattr(
        "iPhoto.library.workers.face_scan_worker.FaceClusterPipeline",
        FakePipeline,
    )

    worker.run()

    assert global_repo.get_rows_by_ids(["asset-a"])["asset-a"]["face_status"] == "pending"
    assert messages[-1] == FaceScanStatus(FaceScanStatusCode.PAUSED, "compiled dependency missing")


def test_scanner_worker_does_not_emit_batch_for_failed_persist(tmp_path: Path) -> None:
    class FailingScanService:
        def scan_album(self, root: Path, **kwargs):
            kwargs["batch_failed_callback"](1)
            return SimpleNamespace(rows=[], failed_count=1)

    signals = ScannerSignals()
    emitted_batches: list[object] = []
    failed_batches: list[tuple[Path, int]] = []
    signals.batchCommitted.connect(emitted_batches.append)
    signals.batchFailed.connect(lambda root, count: failed_batches.append((root, count)))

    worker = ScannerWorker(tmp_path, [], [], signals, scan_service=FailingScanService())
    worker.run()

    assert emitted_batches == []
    assert failed_batches == [(tmp_path, 1)]
    assert worker.failed_count == 1


@pytest.fixture
def recognition_edit_library(tmp_path):
    """A includes a correct automatic face and one misassigned manual face."""
    from dataclasses import replace
    from iPhoto.application.services.recognition_edit_service import RecognitionEditService

    root = tmp_path / "EditLibrary"
    root.mkdir()
    get_global_repository(root).write_rows(
        [
            {"rel": f"{key}.jpg", "id": key, "media_type": 0}
            for key in ("photo", "other-a", "other-b", "pet-photo")
        ]
    )
    people = create_people_service(root)
    repo = people.repository()
    faces = [
        _face_record(face_id="FA", asset_id="photo", asset_rel="photo.jpg", person_id="A"),
        _face_record(face_id="FA2", asset_id="other-a", asset_rel="other-a.jpg", person_id="A"),
        _face_record(face_id="FB0", asset_id="other-b", asset_rel="other-b.jpg", person_id="B"),
        _face_record(face_id="FB1", asset_id="pet-photo", asset_rel="pet-photo.jpg", person_id="B"),
    ]
    persons = [
        _person_record(person_id="A", key_face_id="FA", face_count=2, name="Alice"),
        _person_record(person_id="B", key_face_id="FB0", face_count=2, name="Bob"),
    ]
    repo.replace_all(faces, persons)
    repo.state_repository.sync_scan_results(persons, faces)
    repo.state_repository.add_manual_face(
        replace(
            _manual_face_record(
                face_id="FB",
                asset_id="photo",
                asset_rel="photo.jpg",
                person_id="A",
                thumbnail_path="thumbnails/manual.png",
            ),
            box_x=220,
            box_y=60,
        )
    )
    pets = create_pet_service(root)
    pets.repository().replace_all(
        [
            _pet_detection_record(
                detection_id="DP", asset_id="pet-photo", asset_rel="pet-photo.jpg", pet_id="P"
            ),
            _pet_detection_record(
                detection_id="DQ", asset_id="other-b", asset_rel="other-b.jpg", pet_id="Q"
            ),
        ],
        [
            _pet_record(pet_id="P", key_detection_id="DP", detection_count=1, name="Miso"),
            _pet_record(pet_id="Q", key_detection_id="DQ", detection_count=1, name="Other"),
        ],
    )
    merges = Mock(wraps=RecognitionMergeService(people, pets))
    edits = RecognitionEditService(
        people_service=people,
        pet_service=pets,
        merge_service=merges,
        mutation_coordinator=people._ensure_mutation_coordinator(),
    )
    yield root, people, pets, edits, merges
    people.shutdown()
    pets.shutdown()


def _edit_request(service, asset_id, annotation_id, target):
    from iPhoto.application.services.recognition_edit_service import annotation_edit_context
    from iPhoto.domain.recognition_edits import IdentityRef, IdentitySelectionRequest

    records = (
        service.list_asset_face_annotations(asset_id)
        if isinstance(service, PeopleService)
        else service.list_asset_pet_annotations(asset_id)
    )
    record = next(
        r
        for r in records
        if getattr(r, "face_id", getattr(r, "detection_id", None)) == annotation_id
    )
    return IdentitySelectionRequest(
        annotation_edit_context(asset_id, record), IdentityRef.parse(target)
    )


@pytest.mark.parametrize(
    ("source", "redirect_target"),
    [
        ("auto", None),
        ("manual", None),
        ("rescanned-auto", None),
        ("auto", "B"),
        ("auto", "A"),
    ],
)
def test_person_cover_fallback_honors_effective_face_identity(
    recognition_edit_library, source: str, redirect_target: str | None
) -> None:
    from iPhoto.domain.recognition_edits import RecognitionEditStatus

    root, people, pets, edits, _merges = recognition_edit_library
    repository = people.repository()
    faces = [
        replace(
            face,
            thumbnail_path=(
                None
                if source == "manual" and face.face_id == "FA"
                else f"thumbnails/{face.face_id}.jpg"
            ),
        )
        for face in repository.get_all_faces()
    ]
    repository.replace_all(faces, repository.get_all_person_records())
    for face in faces:
        if face.thumbnail_path:
            _write_image(repository.db_path.parent, face.thumbnail_path)
    manual_crop = _write_image(repository.db_path.parent, "thumbnails/manual.png")
    assert people.set_cluster_cover("A", "FA2")
    face_id = "FB" if source == "manual" else "FA"
    outcome = edits.reassign_annotation(_edit_request(people, "photo", face_id, "pet:P"))
    assert outcome.status == RecognitionEditStatus.CHANGED
    if source == "rescanned-auto":
        _, _, face_id, _, _ = _replace_cross_kind_assignment_source(people, pets, "person")
    if redirect_target is not None:
        merged = people.merge_identities("pet:P", f"person:{redirect_target}")
        assert merged is not None and merged.merged
    saved_assignments = repository.state_repository.get_annotation_identity_assignments(
        [("person", face_id)]
    )
    saved_cover = repository.state_repository.get_person_cover("A")

    assets = get_global_repository(root)
    assets.append_rows([{"id": "other-a", "rel": "other-a.jpg", "is_deleted": 1}])
    summary = next(summary for summary in people.list_clusters() if summary.person_id == "A")

    # The photo still belongs to A through its other face, so asset-level
    # membership alone cannot validate the candidate crop.
    assert "photo" in people.cluster_asset_ids("A")
    if redirect_target == "A":
        expected_crop = (repository.db_path.parent / "thumbnails/FA.jpg").resolve()
    elif source == "manual":
        expected_crop = None
    else:
        expected_crop = manual_crop.resolve()
    assert summary.thumbnail_path == expected_crop
    assert repository.state_repository.get_annotation_identity_assignments(
        [("person", face_id)]
    ) == saved_assignments
    assert repository.state_repository.get_person_cover("A") == saved_cover

    assets.append_rows([{"id": "other-a", "rel": "other-a.jpg", "is_deleted": 0}])
    restored = next(summary for summary in people.list_clusters() if summary.person_id == "A")
    assert restored.thumbnail_path == (repository.db_path.parent / "thumbnails/FA2.jpg").resolve()


@pytest.mark.parametrize("source", ["auto", "manual", "rescanned-auto"])
@pytest.mark.parametrize("membership", ["assignment", "redirect"])
def test_person_cover_fallback_includes_faces_from_other_source_identities(
    recognition_edit_library, source: str, membership: str
) -> None:
    from iPhoto.domain.recognition_edits import RecognitionEditStatus

    root, people, pets, edits, merges = recognition_edit_library
    repository = people.repository()
    state = repository.state_repository
    faces = [
        replace(
            face,
            thumbnail_path=(
                f"thumbnails/{face.face_id}.jpg"
                if face.face_id == "FA2" or (source != "manual" and face.face_id == "FB1")
                else None
            ),
        )
        for face in repository.get_all_faces()
    ]
    repository.replace_all(faces, repository.get_all_person_records())
    original_cover = _write_image(repository.db_path.parent, "thumbnails/FA2.jpg")
    assert people.set_cluster_cover("A", "FA2")
    face_id = "FB1"
    crop_rel = "thumbnails/FB1.jpg"
    if source == "manual":
        face_id = "manual-b"
        crop_rel = "thumbnails/manual-b.jpg"
        state.upsert_manual_face(
            _manual_face_record(
                face_id=face_id,
                asset_id="pet-photo",
                asset_rel="pet-photo.jpg",
                person_id="B",
                thumbnail_path=crop_rel,
            )
        )
    expected_crop = _write_image(repository.db_path.parent, crop_rel)
    if membership == "assignment":
        outcome = edits.reassign_annotation(_edit_request(people, "pet-photo", face_id, "pet:P"))
        assert outcome.status == RecognitionEditStatus.CHANGED
    else:
        assert merges.merge("person:B", "pet:P").merged
    assert merges.merge("pet:P", "person:A").merged
    if source == "rescanned-auto":
        fresh_face_id = "FB1-rescanned"
        repository.replace_all(
            [
                replace(face, face_id=fresh_face_id) if face.face_id == face_id else face
                for face in repository.get_all_faces()
            ],
            repository.get_all_person_records(),
        )
        face_id = fresh_face_id
    saved_assignments = state.get_annotation_identity_assignments([("person", face_id)])
    saved_redirects = state.get_identity_redirects()
    saved_cover = state.get_person_cover("A")
    queries = RecognitionQueryService(root, people_service=people, pet_service=pets)
    assert queries.load_dashboard().people[0].thumbnail_path == original_cover

    assets = get_global_repository(root)
    assets.append_rows(
        [{"id": key, "rel": f"{key}.jpg", "is_deleted": 1} for key in ("photo", "other-a")]
    )
    queries.invalidate()

    assert "pet-photo" in people.cluster_asset_ids("A")
    summary = next(summary for summary in people.list_clusters() if summary.person_id == "A")
    assert summary.thumbnail_path == expected_crop
    assert summary.asset_count == len(people.cluster_asset_ids("A"))
    dashboard_summary = next(row for row in queries.load_dashboard().people if row.person_id == "A")
    assert dashboard_summary.thumbnail_path == expected_crop
    restarted = create_people_service(root)
    try:
        restarted_summary = next(row for row in restarted.list_clusters() if row.person_id == "A")
        assert restarted_summary.thumbnail_path == expected_crop
    finally:
        restarted.shutdown()
    assert state.get_annotation_identity_assignments([("person", face_id)]) == saved_assignments
    assert state.get_identity_redirects() == saved_redirects
    assert state.get_person_cover("A") == saved_cover

    assets.append_rows(
        [{"id": key, "rel": f"{key}.jpg", "is_deleted": 0} for key in ("photo", "other-a")]
    )
    restored_summary = next(row for row in people.list_clusters() if row.person_id == "A")
    assert restored_summary.thumbnail_path == original_cover


def _replace_cross_kind_assignment_source(people, pets, source):
    """Model the new UUIDs emitted by detection while retaining stable geometry keys."""
    from dataclasses import replace

    if source == "person":
        repo = people.repository()
        old = next(face for face in repo.get_all_faces() if face.face_id == "FA")
        faces = [
            replace(face, face_id="FA-rescanned") if face.face_id == "FA" else face
            for face in repo.get_all_faces()
        ]
        persons = [
            replace(person, key_face_id="FA-rescanned")
            if person.key_face_id == "FA" else person
            for person in repo.get_all_person_records()
        ]
        repo.replace_all(faces, persons)
        return "person", "FA", "FA-rescanned", "photo", old.face_key
    repo = pets.repository()
    old = repo.get_detection("DP")
    fresh = replace(old, detection_id="DP-rescanned")
    if source == "pet_incremental":
        repo.replace_assets_incrementally([old.asset_id], [fresh], distance_threshold=0.42)
    else:
        detections = [
            fresh if detection.detection_id == "DP" else detection
            for detection in repo.get_all_detections()
        ]
        records = [
            replace(pet, key_detection_id=fresh.detection_id)
            if pet.key_detection_id == "DP" else pet
            for pet in repo.get_all_pet_records()
        ]
        repo.replace_all(detections, records)
    return "pet", "DP", "DP-rescanned", "pet-photo", old.pet_key


@pytest.mark.parametrize("source", ["person", "pet_incremental", "pet_rebuild"])
@pytest.mark.parametrize("legacy_assignment", [False, True])
def test_cross_kind_assignment_survives_new_detection_ids(
    recognition_edit_library, source, legacy_assignment
):
    from contextlib import closing

    _root, people, pets, _edits, _merges = recognition_edit_library
    kind = "person" if source == "person" else "pet"
    old_id = "FA" if kind == "person" else "DP"
    target = "pet:P" if kind == "person" else "person:A"
    if kind == "person":
        people.repository().state_repository.move_manual_face("FB", "B")
    group = people.create_group([target, "person:B"])
    assert group is not None
    assert ("photo" if kind == "person" else "pet-photo") not in people.group_asset_ids(
        group.group_id
    )
    assert people.reassign_detection_identity(
        source_kind=kind, source_annotation_id=old_id, target_identity=target
    )
    state = people.repository().state_repository
    if legacy_assignment:
        # Old installations persisted the UUID alone. Upgrade must capture its
        # stable key while the old runtime row is still available.
        with closing(state._connect()) as connection:
            connection.execute(
                "UPDATE annotation_identity_assignments SET source_annotation_key = NULL"
            )
            connection.commit()
        # Migration happens on the repository's first snapshot write after upgrade.
        if kind == "pet":
            repository = pets.repository()
            pets._repository = PetRepository(
                repository.db_path, repository.state_repository.db_path
            )

    _, _, fresh_id, asset_id, stable_key = _replace_cross_kind_assignment_source(
        people, pets, source
    )
    service = people if kind == "person" else pets
    annotations = (
        service.list_asset_face_annotations(asset_id)
        if kind == "person" else service.list_asset_pet_annotations(asset_id)
    )
    annotation = next(
        row for row in annotations
        if getattr(row, "face_id", getattr(row, "detection_id", None)) == fresh_id
    )
    assert (annotation.canonical_identity_kind, annotation.canonical_identity_id) == tuple(
        target.split(":")
    )
    if kind == "person":
        assert asset_id in pets.pet_asset_ids("P")
        assert asset_id not in people.cluster_asset_ids("A")
    else:
        assert asset_id in people.cluster_asset_ids("A")
        assert asset_id not in pets.pet_asset_ids("P")
    assert asset_id in people.group_asset_ids(group.group_id)
    reopened = FaceStateRepository(state.db_path)
    assert reopened.get_annotation_identity_assignments([(kind, fresh_id)]) == {
        (kind, fresh_id): tuple(target.split(":"))
    }
    with closing(reopened._connect()) as connection:
        assert connection.execute(
            "SELECT source_annotation_key FROM annotation_identity_assignments"
        ).fetchone()[0] == stable_key


@pytest.mark.parametrize("source", ["person", "pet_incremental"])
@pytest.mark.parametrize("operation", ["move", "delete", "new_identity"])
def test_rescanned_cross_kind_assignment_can_be_cleared(
    recognition_edit_library, source, operation
):
    _root, people, pets, _edits, _merges = recognition_edit_library
    kind = "person" if source == "person" else "pet"
    assert people.reassign_detection_identity(
        source_kind=kind,
        source_annotation_id="FA" if kind == "person" else "DP",
        target_identity="pet:P" if kind == "person" else "person:A",
    )
    _, old_id, fresh_id, _, _ = _replace_cross_kind_assignment_source(people, pets, source)
    if kind == "person":
        changed = (
            people.move_face_to_person(fresh_id, "A") if operation == "move"
            else people.delete_face(fresh_id) if operation == "delete"
            else people.move_face_to_new_person(fresh_id, "New person")
        )
    else:
        changed = (
            pets.move_detection_to_pet(fresh_id, "P") if operation == "move"
            else pets.delete_detection(fresh_id) if operation == "delete"
            else pets.move_detection_to_new_pet(fresh_id, "New pet")
        )
    assert changed
    assert people.repository().state_repository.get_annotation_identity_assignments(
        [(kind, old_id), (kind, fresh_id)]
    ) == {}


@pytest.mark.parametrize("source", ["person", "pet_rebuild"])
def test_cross_kind_assignment_survives_empty_runtime_rebuild(
    recognition_edit_library, source
):
    from dataclasses import replace

    _root, people, pets, _edits, _merges = recognition_edit_library
    kind = "person" if source == "person" else "pet"
    source_id = "FA" if kind == "person" else "DP"
    target = "pet:P" if kind == "person" else "person:A"
    assert people.reassign_detection_identity(
        source_kind=kind, source_annotation_id=source_id, target_identity=target
    )
    repo = people.repository() if kind == "person" else pets.repository()
    if kind == "person":
        detections = [
            replace(face, face_id=f"rebuilt-{face.face_id}") for face in repo.get_all_faces()
        ]
        records = [
            replace(person, key_face_id=f"rebuilt-{person.key_face_id}")
            for person in repo.get_all_person_records()
        ]
    else:
        detections = [
            replace(pet, detection_id=f"rebuilt-{pet.detection_id}")
            for pet in repo.get_all_detections()
        ]
        records = [
            replace(pet, key_detection_id=f"rebuilt-{pet.key_detection_id}")
            for pet in repo.get_all_pet_records()
        ]
    repo.replace_all([], [])
    # A choice remains durable while its disposable runtime detection is absent.
    repo.replace_all(detections, records)
    assert people.repository().state_repository.get_annotation_identity_assignments(
        [(kind, f"rebuilt-{source_id}")]
    ) == {(kind, f"rebuilt-{source_id}"): tuple(target.split(":"))}
    asset_id = "photo" if kind == "person" else "pet-photo"
    assert asset_id in (
        pets.pet_asset_ids("P") if kind == "person" else people.cluster_asset_ids("A")
    )


@pytest.mark.parametrize("source", ["person", "pet_incremental"])
def test_cross_kind_assignment_recovery_keeps_stable_detection_key(
    recognition_edit_library, monkeypatch, source
):
    import iPhoto.people.service as service_module

    _root, people, pets, _edits, _merges = recognition_edit_library
    kind = "person" if source == "person" else "pet"
    target = "pet:P" if kind == "person" else "person:A"

    def fail_before_assignment(*args, **kwargs):
        raise OSError("interrupted before assignment")

    with monkeypatch.context() as patcher:
        patcher.setattr(
            service_module,
            "apply_detection_assignment_with_group_refresh",
            fail_before_assignment,
        )
        with pytest.raises(OSError, match="interrupted before assignment"):
            people.reassign_detection_identity(
                source_kind=kind,
                source_annotation_id="FA" if kind == "person" else "DP",
                target_identity=target,
            )
    _, _, fresh_id, asset_id, stable_key = _replace_cross_kind_assignment_source(
        people, pets, source
    )
    journal = people._ensure_mutation_coordinator()
    pending = journal.unfinished()
    assert pending[0].payload["source_annotation_key"] == stable_key
    assert journal.recover_pending()
    assert journal.unfinished() == ()
    state = people.repository().state_repository
    assert state.get_annotation_identity_assignments([(kind, fresh_id)]) == {
        (kind, fresh_id): tuple(target.split(":"))
    }
    assert asset_id in (
        pets.pet_asset_ids("P") if kind == "person" else people.cluster_asset_ids("A")
    )


def test_annotation_assignment_schema_upgrade_preserves_existing_rows(tmp_path):
    import sqlite3
    from contextlib import closing

    path = tmp_path / "face_state.db"
    with closing(sqlite3.connect(path)) as connection:
        connection.execute(
            """
            CREATE TABLE annotation_identity_assignments (
                source_kind TEXT NOT NULL,
                source_annotation_id TEXT NOT NULL,
                target_kind TEXT NOT NULL,
                target_id TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                PRIMARY KEY(source_kind, source_annotation_id)
            )
            """
        )
        connection.execute(
            "INSERT INTO annotation_identity_assignments VALUES (?, ?, ?, ?, ?)",
            ("person", "manual-face", "pet", "P", "2026-01-01"),
        )
        connection.commit()
    state = FaceStateRepository(path)
    assert state.get_annotation_identity_assignments([("person", "manual-face")]) == {
        ("person", "manual-face"): ("pet", "P")
    }
    assert state.clear_annotation_identity_assignment("person", "manual-face")


def test_manual_inline_correction_preserves_other_faces_and_record(recognition_edit_library):
    from dataclasses import replace
    from iPhoto.domain.recognition_edits import RecognitionEditStatus

    root, people, pets, edits, merges = recognition_edit_library
    repo = people.repository()
    before = repo.state_repository.get_manual_face("FB")
    other_faces = [(f.face_id, f.person_id) for f in repo.get_all_faces()]
    request = _edit_request(people, "photo", "FB", "person:B")
    assert edits.reassign_annotation(request).status == RecognitionEditStatus.CHANGED
    assert repo.state_repository.get_manual_face("FB") == replace(before, person_id="B")
    assert len(repo.state_repository.get_manual_faces()) == 1
    assert [(f.face_id, f.person_id) for f in repo.get_all_faces()] == other_faces
    assert repo.state_repository.get_identity_redirects() == []
    merges.merge.assert_not_called()
    # Reopening repositories and rebuilding runtime facts must retain durable choices.
    repo.replace_all(repo.get_all_faces(), repo.get_all_person_records())
    reopened = FaceRepository(repo.db_path, repo.state_repository.db_path)
    records = {r.face_id: r for r in reopened.list_asset_face_annotations("photo")}
    assert records["FA"].canonical_identity_id == "A"
    assert records["FB"].canonical_identity_id == "B"
    assert records["FB"].is_manual


@pytest.mark.parametrize("face_id", ["FA", "FB"])
def test_person_pet_person_roundtrip_clears_override_and_repairs_groups(
    recognition_edit_library, face_id
):
    from iPhoto.domain.recognition_edits import RecognitionEditStatus

    root, people, pets, edits, merges = recognition_edit_library
    people.create_group(["person:A", "person:B"])
    pet_group = people.create_group(["pet:P", "person:A"])
    # Keep an A detection in the same photo as the moved face.
    repo = people.repository()
    assert (
        edits.reassign_annotation(_edit_request(people, "photo", face_id, "pet:P")).status
        == RecognitionEditStatus.CHANGED
    )
    annotation = next(
        r for r in people.list_asset_face_annotations("photo") if r.face_id == face_id
    )
    assert (annotation.canonical_identity_kind, annotation.canonical_identity_id) == ("pet", "P")
    assert "photo" in pets.build_pet_query("P").asset_ids
    assert "photo" in people.group_asset_ids(pet_group.group_id)
    assert (
        edits.reassign_annotation(_edit_request(people, "photo", face_id, "person:A")).status
        == RecognitionEditStatus.CHANGED
    )
    annotation = next(
        r for r in people.list_asset_face_annotations("photo") if r.face_id == face_id
    )
    assert (annotation.canonical_identity_kind, annotation.canonical_identity_id) == ("person", "A")
    assert repo.state_repository.get_annotation_identity_assignments([("person", face_id)]) == {}
    assert "photo" not in pets.build_pet_query("P").asset_ids
    assert people.group_asset_ids(pet_group.group_id) == []
    merges.merge.assert_not_called()


def test_pet_person_pet_roundtrip_removes_single_detection_override(recognition_edit_library):
    from iPhoto.domain.recognition_edits import RecognitionEditStatus

    root, people, pets, edits, merges = recognition_edit_library
    assert (
        edits.reassign_annotation(_edit_request(pets, "pet-photo", "DP", "person:A")).status
        == RecognitionEditStatus.CHANGED
    )
    assert "pet-photo" in people.build_cluster_query("A").asset_ids
    assert (
        edits.reassign_annotation(_edit_request(pets, "pet-photo", "DP", "pet:P")).status
        == RecognitionEditStatus.CHANGED
    )
    annotation = pets.list_asset_pet_annotations("pet-photo")[0]
    assert (annotation.canonical_identity_kind, annotation.canonical_identity_id) == ("pet", "P")
    assert (
        people.repository().state_repository.get_annotation_identity_assignments([("pet", "DP")])
        == {}
    )
    assert "pet-photo" not in people.build_cluster_query("A").asset_ids
    merges.merge.assert_not_called()


@pytest.mark.parametrize("source", ["auto", "manual", "pet"])
def test_move_to_new_identity_clears_cross_kind_override(recognition_edit_library, source):
    root, people, pets, edits, merges = recognition_edit_library
    if source == "pet":
        people.reassign_detection_identity(
            source_kind="pet", source_annotation_id="DP", target_identity="person:A"
        )
        created = pets.move_detection_to_new_pet("DP", "New pet")
        record = pets.list_asset_pet_annotations("pet-photo")[0]
        ref = ("pet", "DP")
    else:
        face_id = "FA" if source == "auto" else "FB"
        people.reassign_detection_identity(
            source_kind="person", source_annotation_id=face_id, target_identity="pet:P"
        )
        created = people.move_face_to_new_person(face_id, "New person")
        record = next(
            r for r in people.list_asset_face_annotations("photo") if r.face_id == face_id
        )
        ref = ("person", face_id)
    assert created
    assert record.canonical_identity_id == created
    assert record.canonical_identity_kind == ref[0]
    assert people.repository().state_repository.get_annotation_identity_assignments([ref]) == {}


@pytest.mark.parametrize("source", ["auto", "manual", "pet"])
@pytest.mark.parametrize("failure_stage", ["before_sync", "after_cleanup"])
def test_move_recovery_replays_override_cleanup_and_group_refresh(
    recognition_edit_library, monkeypatch, source, failure_stage
):
    root, people, pets, edits, merges = recognition_edit_library
    kind = "pet" if source == "pet" else "person"
    annotation_id = {"auto": "FA", "manual": "FB", "pet": "DP"}[source]
    target = "person:A" if source == "pet" else "pet:P"
    assert people.reassign_detection_identity(
        source_kind=kind, source_annotation_id=annotation_id, target_identity=target
    )
    repo = pets.repository() if source == "pet" else people.repository()
    operation_id = "test-roundtrip-recovery"

    def fail_sync(self, *args):
        raise OSError("injected after runtime commit")

    with monkeypatch.context() as patcher:
        if failure_stage == "before_sync":
            patcher.setattr(type(repo), "complete_runtime_state_sync", fail_sync)
        else:
            patcher.setattr(FaceRepository, "refresh_group_assets_for_identity_refs", fail_sync)
        with pytest.raises(OSError, match="after runtime commit"):
            if source == "pet":
                repo.move_detection_to_pet(annotation_id, "P", operation_id=operation_id)
            else:
                repo.move_face_to_person(annotation_id, "A", operation_id=operation_id)
    assert bool(
        people.repository().state_repository.get_annotation_identity_assignments(
            [(kind, annotation_id)]
        )
    ) == (failure_stage == "before_sync")
    expected_target = "person:A" if source == "pet" else "pet:P"
    assert repo.get_runtime_commit(operation_id)["cleared_identity_assignment"] == expected_target
    repo.complete_runtime_state_sync(operation_id)
    repo.complete_runtime_state_sync(operation_id)
    assert (
        people.repository().state_repository.get_annotation_identity_assignments(
            [(kind, annotation_id)]
        )
        == {}
    )
    assert repo.get_runtime_commit(operation_id)["state_synced"]
    if source == "pet":
        assert "pet-photo" not in people.build_cluster_query("A").asset_ids
    else:
        assert "photo" not in pets.build_pet_query("P").asset_ids


@pytest.mark.parametrize("entrypoint", ["inline", "info_panel"])
def test_qt_manual_correction_reaches_persistence_and_refreshes_label(
    recognition_edit_library, qapp, entrypoint, tmp_path
):
    from PySide6.QtCore import QRectF, Qt, Signal
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QWidget
    from iPhoto.gui.coordinators.playback_coordinator import PlaybackCoordinator
    from iPhoto.gui.ui.widgets.face_name_overlay import FaceNameOverlayWidget
    from iPhoto.gui.ui.widgets.recognition_annotations import RecognitionIdentitySuggestion

    class Viewer(QWidget):
        viewTransformChanged = Signal()
        firstFrameReady = Signal()

        def has_image_content(self):
            return True

        def image_rect_to_viewport(self, x, y, width, height, **kwargs):
            return QRectF(x, y, width, height)

    root, people, pets, edits, merges = recognition_edit_library
    surface = QWidget()
    surface.resize(640, 360)
    viewer = Viewer(surface)
    viewer.setGeometry(surface.rect())
    overlay = FaceNameOverlayWidget(surface)
    overlay.setGeometry(surface.rect())
    overlay.set_viewer(viewer)
    coordinator = PlaybackCoordinator.__new__(PlaybackCoordinator)
    coordinator._recognition_edit_service = edits
    coordinator._face_name_overlay = overlay
    coordinator._recognition_query_service = Mock()
    coordinator._current_presentation = SimpleNamespace(asset_id="photo")
    coordinator._refresh_info_panel_faces = Mock()
    coordinator._people_dashboard_refresh_callback = Mock()

    def refresh():
        records = [
            face_annotation_adapter(r, "photo") for r in people.list_asset_face_annotations("photo")
        ]
        overlay.set_annotations(records)
        overlay.set_overlay_active(True)
        viewer.viewTransformChanged.emit()

    coordinator._refresh_face_name_overlay_for_current_presentation = refresh
    overlay.annotationReassignmentSubmitted.connect(
        coordinator._handle_annotation_reassignment_submitted
    )
    overlay.candidateIdentityMergeSubmitted.connect(
        coordinator._handle_candidate_identity_merge_submitted
    )
    overlay.renameSubmitted.connect(coordinator._handle_face_name_rename_submitted)
    overlay.set_identity_suggestions([RecognitionIdentitySuggestion("person:B", "Bob", None)])
    surface.show()
    viewer.show()
    refresh()
    qapp.processEvents()
    try:
        if entrypoint == "inline":
            overlay._start_editing("person:FB")
            qapp.processEvents()
            surface.grab().save(str(tmp_path / "inline-before.png"))
            editor = overlay._editor
            editor.setText("Bo")
            editor._completer.setCompletionPrefix("Bo")
            assert editor._completer.setCurrentRow(0)
            editor._completer.complete()
            qapp.processEvents()
            QTest.keyClick(editor, Qt.Key.Key_Return)
        else:
            coordinator._handle_info_panel_face_move_requested(
                overlay._states["person:FB"].annotation, "person:B"
            )
        qapp.processEvents()
        assert overlay._states["person:FB"].layout.label_text == "Bob"
        assert overlay._states["person:FA"].layout.label_text == "Alice"
        assert people.repository().state_repository.get_manual_face("FB").person_id == "B"
        assert len(people.repository().state_repository.get_manual_faces()) == 1
        merges.merge.assert_not_called()
        coordinator._refresh_info_panel_faces.assert_called_once_with("photo")
        coordinator._people_dashboard_refresh_callback.assert_called_once_with()
        surface.grab().save(str(tmp_path / "inline-after.png"))
    finally:
        overlay.clear_annotations()
        surface.close()
        surface.deleteLater()
        qapp.processEvents()



def test_cross_kind_unnamed_identity_can_take_source_name(recognition_edit_library):
    from iPhoto.application.services.recognition_edit_service import (
        annotation_edit_context,
        current_identity_display_name,
    )
    from iPhoto.domain.recognition_edits import IdentityRenameRequest, RecognitionEditStatus

    root, people, pets, edits, merges = recognition_edit_library
    assert pets.rename_pet("P", None)
    assert people.reassign_detection_identity(
        source_kind="person", source_annotation_id="FA", target_identity="pet:P"
    )
    raw = next(r for r in people.list_asset_face_annotations("photo") if r.face_id == "FA")
    presented = face_annotation_adapter(raw, "photo")
    assert raw.display_name == "Alice"
    assert raw.canonical_display_name is None
    assert presented.canonical_display_name is None
    assert presented.display_name is None
    request = IdentityRenameRequest(
        annotation_edit_context("photo", presented), "Alice", None
    )
    assert current_identity_display_name(presented) is None
    assert edits.rename_identity(request).status == RecognitionEditStatus.CHANGED
    assert {pet.pet_id: pet.name for pet in pets.list_pets(include_candidates=True)}["P"] == "Alice"
    merges.merge.assert_not_called()


def test_confirmed_stale_editor_cannot_overwrite_new_identity_name(recognition_edit_library):
    from iPhoto.application.services.recognition_edit_service import annotation_edit_context
    from iPhoto.domain.recognition_edits import IdentityRenameRequest, RecognitionEditStatus

    root, people, pets, edits, merges = recognition_edit_library
    people.repository().state_repository.confirm_person("A")
    opened = next(r for r in people.list_asset_face_annotations("photo") if r.face_id == "FA")
    request = IdentityRenameRequest(
        annotation_edit_context("photo", opened), "Bob from stale editor", "Alice"
    )
    assert people.rename_cluster("A", "Carol")
    outcome = edits.rename_identity(request)
    assert outcome.status == RecognitionEditStatus.REJECTED
    assert outcome.failure == "context_changed"
    assert {person.person_id: person.name for person in people.list_clusters(include_candidates=True)}[
        "A"
    ] == "Carol"
    merges.merge.assert_not_called()


@pytest.mark.parametrize("operation", ["delete", "move", "move_new"])
def test_ordinary_pet_detection_mutation_never_refreshes_all_people_groups(
    recognition_edit_library, monkeypatch, operation
):
    root, people, pets, edits, merges = recognition_edit_library
    relevant = people.create_group(["pet:P", "person:A"])
    unrelated = people.create_group(["pet:Q", "person:B"])
    assert relevant is not None and unrelated is not None
    refreshed = []
    original = FaceRepository.refresh_group_assets
    monkeypatch.setattr(
        FaceRepository,
        "refresh_all_group_assets",
        lambda self: pytest.fail("ordinary detection mutation enumerated every People group"),
    )
    monkeypatch.setattr(
        FaceRepository,
        "refresh_group_assets",
        lambda self, group_id: (refreshed.append(group_id), original(self, group_id))[1],
    )
    if operation == "delete":
        assert pets.delete_detection("DP")
    elif operation == "move":
        assert pets.move_detection_to_pet_with_outcome("DP", "Q").succeeded
    else:
        assert pets.move_detection_to_new_pet("DP", "New pet")
    assert relevant.group_id in refreshed
    if operation == "move":
        assert unrelated.group_id in refreshed
    else:
        assert unrelated.group_id not in refreshed


def test_override_cleanup_refreshes_only_native_and_previous_target_groups(
    recognition_edit_library, monkeypatch
):
    root, people, pets, edits, merges = recognition_edit_library
    target_group = people.create_group(["person:A", "person:B"])
    native_group = people.create_group(["pet:P", "person:A"])
    unrelated_group = people.create_group(["pet:Q", "person:B"])
    assert target_group and native_group and unrelated_group
    assert people.reassign_detection_identity(
        source_kind="pet", source_annotation_id="DP", target_identity="person:A"
    )
    refreshed = []
    original = FaceRepository.refresh_group_assets
    monkeypatch.setattr(
        FaceRepository,
        "refresh_all_group_assets",
        lambda self: pytest.fail("override cleanup enumerated every People group"),
    )
    monkeypatch.setattr(
        FaceRepository,
        "refresh_group_assets",
        lambda self, group_id: (refreshed.append(group_id), original(self, group_id))[1],
    )
    assert pets.move_detection_to_pet_with_outcome("DP", "P").succeeded
    assert set(refreshed) == {target_group.group_id, native_group.group_id}
    assert unrelated_group.group_id not in refreshed


def test_pet_override_cleanup_recovers_through_global_journal(
    recognition_edit_library, monkeypatch
):
    root, people, pets, edits, merges = recognition_edit_library
    target_group = people.create_group(["person:A", "person:B"])
    native_group = people.create_group(["pet:P", "person:A"])
    assert target_group and native_group
    assert people.reassign_detection_identity(
        source_kind="pet", source_annotation_id="DP", target_identity="person:A"
    )
    calls = 0
    original = FaceRepository.refresh_group_assets_for_identity_refs

    def fail_after_cleanup(self, refs):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise OSError("injected targeted group refresh failure")
        return original(self, refs)

    with monkeypatch.context() as patcher:
        patcher.setattr(
            FaceRepository,
            "refresh_group_assets_for_identity_refs",
            fail_after_cleanup,
        )
        with pytest.raises(OSError, match="targeted group refresh"):
            pets.move_detection_to_pet_with_outcome("DP", "P")

    state = people.repository().state_repository
    assert state.get_annotation_identity_assignments([("pet", "DP")]) == {}
    journal = RecognitionOperationJournal(
        ensure_work_dir(root) / "recognition" / "operations.db"
    )
    assert [operation.kind for operation in journal.unfinished()] == ["pet_move_detection"]
    # Any subsequent mutation first replays the committed runtime operation.
    assert pets.rename_pet("Q", "Other updated")
    assert journal.unfinished() == ()
    assert people.group_asset_ids(target_group.group_id) == []
    assert people.group_asset_ids(native_group.group_id) == []


def test_legacy_pet_runtime_commit_keeps_full_refresh_recovery_fallback(
    recognition_edit_library, monkeypatch
):
    from contextlib import closing

    root, people, pets, edits, merges = recognition_edit_library
    repository = pets.repository()
    operation_id = "legacy-pet-move-without-assignment-target"
    with closing(repository._connect()) as connection:
        repository._write_runtime_commit(
            connection,
            operation_id,
            {
                "operation_kind": "pet_move_detection",
                "affected_pet_ids": ["P"],
                "changed_pet_ids": ["P"],
                "changed_asset_ids": ["pet-photo"],
                "detection_id": "DP",
                "source_pet_id": "P",
                "target_pet_id": "P",
            },
        )
        connection.commit()
    refresh_calls = []
    original_refresh = FaceRepository.refresh_all_group_assets

    def refresh(instance):
        refresh_calls.append(1)
        return original_refresh(instance)

    monkeypatch.setattr(FaceRepository, "refresh_all_group_assets", refresh)
    result = repository.complete_runtime_state_sync(operation_id)
    assert result is not None and result["state_synced"]
    assert refresh_calls == [1]


def _prepare_overridden_people_delete(people, face_id):
    """Give B a witness on the face asset so the target group's cache is observable."""
    state = people.repository().state_repository
    state.add_manual_face(
        _manual_face_record(
            face_id="delete-witness-b",
            asset_id="photo",
            asset_rel="photo.jpg",
            person_id="B",
        )
    )
    target_group = people.create_group(["pet:P", "person:B"])
    unrelated_group = people.create_group(["pet:Q", "person:B"])
    assert target_group is not None and unrelated_group is not None
    assert people.reassign_detection_identity(
        source_kind="person",
        source_annotation_id=face_id,
        target_identity="pet:P",
    )
    assert "photo" in people.group_asset_ids(target_group.group_id)
    assert people.group_asset_ids(unrelated_group.group_id) == ["other-b"]
    return target_group, unrelated_group


@pytest.mark.parametrize("face_id", ["FA", "FB"])
def test_delete_cross_kind_overridden_face_refreshes_target_groups(
    recognition_edit_library, monkeypatch, face_id
):
    root, people, pets, edits, merges = recognition_edit_library
    target_group, unrelated_group = _prepare_overridden_people_delete(people, face_id)
    refreshed = []
    original_refresh = FaceRepository.refresh_group_assets
    monkeypatch.setattr(
        FaceRepository,
        "refresh_all_group_assets",
        lambda self: pytest.fail("new People delete used the legacy full-refresh fallback"),
    )
    monkeypatch.setattr(
        FaceRepository,
        "refresh_group_assets",
        lambda self, group_id: (
            refreshed.append(group_id),
            original_refresh(self, group_id),
        )[1],
    )

    event = people.coordinator.delete_face(face_id)

    assert event is not None
    assert target_group.group_id in event.changed_group_ids
    assert set(refreshed) == {target_group.group_id}
    assert unrelated_group.group_id not in refreshed
    assert "photo" not in people.group_asset_ids(target_group.group_id)
    assert people.group_asset_ids(unrelated_group.group_id) == ["other-b"]
    state = people.repository().state_repository
    assert state.get_annotation_identity_assignments([("person", face_id)]) == {}
    if face_id == "FB":
        assert state.get_manual_face(face_id) is None
    else:
        assert all(record.face_id != face_id for record in people.list_asset_face_annotations("photo"))
    commit = people.repository().get_runtime_commit(event.operation_id)
    assert commit is not None
    assert commit["cleared_identity_assignment"] == "pet:P"
    assert target_group.group_id in commit["changed_group_ids"]


@pytest.mark.parametrize("face_id", ["FA", "FB"])
def test_direct_delete_cross_kind_overridden_face_uses_targeted_refresh(
    recognition_edit_library, monkeypatch, face_id
):
    root, people, pets, edits, merges = recognition_edit_library
    target_group, unrelated_group = _prepare_overridden_people_delete(people, face_id)
    monkeypatch.setattr(
        FaceRepository,
        "refresh_all_group_assets",
        lambda self: pytest.fail("direct People delete refreshed every group"),
    )

    result = people.repository().delete_face(face_id)

    assert result is not None
    assert target_group.group_id in result.changed_group_ids
    assert unrelated_group.group_id not in result.changed_group_ids
    assert "photo" not in people.group_asset_ids(target_group.group_id)


@pytest.mark.parametrize("face_id", ["FA", "FB"])
def test_delete_cross_kind_overridden_face_recovery_refreshes_target_groups(
    recognition_edit_library, monkeypatch, face_id
):
    root, people, pets, edits, merges = recognition_edit_library
    target_group, unrelated_group = _prepare_overridden_people_delete(people, face_id)
    original_refresh = FaceRepository.refresh_group_assets_for_identity_refs
    refresh_attempts = 0

    def fail_after_cleanup(self, refs):
        nonlocal refresh_attempts
        refresh_attempts += 1
        if refresh_attempts == 1:
            raise OSError("injected People delete target refresh failure")
        return original_refresh(self, refs)

    with monkeypatch.context() as patcher:
        patcher.setattr(
            FaceRepository,
            "refresh_all_group_assets",
            lambda self: pytest.fail("new delete recovery used a full refresh"),
        )
        patcher.setattr(
            FaceRepository,
            "refresh_group_assets_for_identity_refs",
            fail_after_cleanup,
        )
        with pytest.raises(OSError, match="target refresh failure"):
            people.coordinator.delete_face(face_id)

    state = people.repository().state_repository
    assert state.get_annotation_identity_assignments([("person", face_id)]) == {}
    assert "photo" in people.group_asset_ids(target_group.group_id)
    journal = RecognitionOperationJournal(
        ensure_work_dir(root) / "recognition" / "operations.db"
    )
    pending = journal.unfinished()
    assert [operation.kind for operation in pending] == ["people_delete_face"]
    commit = people.repository().get_runtime_commit(pending[0].operation_id)
    assert commit is not None
    assert commit["cleared_identity_assignment"] == "pet:P"

    assert people.coordinator.delete_face("missing-face") is None
    assert journal.unfinished() == ()
    assert "photo" not in people.group_asset_ids(target_group.group_id)
    assert people.group_asset_ids(unrelated_group.group_id) == ["other-b"]


def test_legacy_people_delete_commit_keeps_full_refresh_recovery_fallback(
    recognition_edit_library, monkeypatch
):
    from contextlib import closing

    root, people, pets, edits, merges = recognition_edit_library
    target_group, _unrelated_group = _prepare_overridden_people_delete(people, "FA")
    repository = people.repository()
    face = next(record for record in repository.get_all_faces() if record.face_id == "FA")
    operation_id = "legacy-people-delete-without-assignment-target"
    with closing(repository._connect()) as connection:
        connection.execute("UPDATE faces SET person_id = NULL WHERE face_id = ?", (face.face_id,))
        repository._write_runtime_commit(
            connection,
            operation_id,
            {
                "operation_kind": "people_delete_face",
                "face_id": face.face_id,
                "face_key": face.face_key,
                "asset_id": face.asset_id,
                "asset_rel": face.asset_rel,
                "changed_asset_ids": [face.asset_id],
                "changed_person_ids": [face.person_id],
            },
        )
        connection.commit()
    refresh_calls = []
    original_refresh = FaceRepository.refresh_all_group_assets

    def refresh_all(instance):
        refresh_calls.append(1)
        return original_refresh(instance)

    monkeypatch.setattr(FaceRepository, "refresh_all_group_assets", refresh_all)
    commit = repository.complete_runtime_state_sync(operation_id)
    assert commit is not None and commit["state_synced"]
    assert refresh_calls == [1]
    assert "photo" not in people.group_asset_ids(target_group.group_id)


def _redirected_source_mutation_library(tmp_path, source_kind):
    root = tmp_path / f"redirected-{source_kind}"
    root.mkdir()
    get_global_repository(root).write_rows(
        [
            {"rel": "shared.jpg", "id": "shared", "media_type": 0},
            {"rel": "target.jpg", "id": "target", "media_type": 0},
        ]
    )
    people = create_people_service(root)
    people_repository = people.repository()
    if source_kind == "person":
        faces = [
            _face_record(
                face_id="FA", asset_id="shared", asset_rel="shared.jpg", person_id="A"
            ),
            _face_record(
                face_id="FB", asset_id="shared", asset_rel="shared.jpg", person_id="B"
            ),
        ]
        persons = [
            _person_record(person_id="A", key_face_id="FA", face_count=1, name="Alice"),
            _person_record(person_id="B", key_face_id="FB", face_count=1, name="Bob"),
        ]
    else:
        faces = [
            _face_record(
                face_id="FA", asset_id="target", asset_rel="target.jpg", person_id="A"
            ),
            _face_record(
                face_id="FB", asset_id="shared", asset_rel="shared.jpg", person_id="B"
            ),
        ]
        persons = [
            _person_record(person_id="A", key_face_id="FA", face_count=1, name="Alice"),
            _person_record(person_id="B", key_face_id="FB", face_count=1, name="Bob"),
        ]
    people_repository.replace_all(faces, persons)
    people_repository.state_repository.sync_scan_results(persons, faces)

    pets = create_pet_service(root)
    pet_repository = pets.repository()
    if source_kind == "pet":
        detections = [
            _pet_detection_record(
                detection_id="DP",
                asset_id="shared",
                asset_rel="shared.jpg",
                pet_id="P",
            ),
            _pet_detection_record(
                detection_id="DQ",
                asset_id="target",
                asset_rel="target.jpg",
                pet_id="Q",
            ),
        ]
        pet_records = [
            _pet_record(pet_id="P", key_detection_id="DP", detection_count=1, name="Miso"),
            _pet_record(pet_id="Q", key_detection_id="DQ", detection_count=1, name="Nori"),
        ]
    else:
        detections = [
            _pet_detection_record(
                detection_id="DP",
                asset_id="target",
                asset_rel="target.jpg",
                pet_id="P",
            )
        ]
        pet_records = [
            _pet_record(pet_id="P", key_detection_id="DP", detection_count=1, name="Miso")
        ]
    pet_repository.replace_all(detections, pet_records)

    if source_kind == "person":
        group = people.create_group(["person:A", "person:B"])
        source, target = "person:A", "pet:P"
    else:
        group = people.create_group(["pet:P", "person:B"])
        source, target = "pet:P", "person:A"
    assert group is not None
    merge = RecognitionMergeService(people, pets).merge(source, target)
    assert merge.merged
    assert people.group_asset_ids(group.group_id) == ["shared"]
    return root, people, pets, group


@pytest.mark.parametrize("source_kind", ["person", "pet"])
@pytest.mark.parametrize("operation", ["delete", "move", "move_new"])
def test_redirected_source_detection_mutation_refreshes_canonical_groups(
    tmp_path, monkeypatch, source_kind, operation
):
    root, people, pets, group = _redirected_source_mutation_library(tmp_path, source_kind)
    refreshed = []
    original_refresh = FaceRepository.refresh_group_assets
    monkeypatch.setattr(
        FaceRepository,
        "refresh_all_group_assets",
        lambda self: pytest.fail("redirected mutation fell back to a full group refresh"),
    )
    monkeypatch.setattr(
        FaceRepository,
        "refresh_group_assets",
        lambda self, group_id: (
            refreshed.append(group_id),
            original_refresh(self, group_id),
        )[1],
    )

    if source_kind == "person":
        if operation == "delete":
            result = people.coordinator.delete_face("FA")
        elif operation == "move":
            result = people.coordinator.move_face_to_person("FA", "B")
        else:
            result = people.coordinator.move_face_to_new_person("FA", "C", "Casey")
        assert result is not None
        assert group.group_id in result.changed_group_ids
    elif operation == "delete":
        assert pets.delete_detection("DP")
    elif operation == "move":
        assert pets.move_detection_to_pet_with_outcome("DP", "Q").succeeded
    else:
        assert pets.move_detection_to_new_pet("DP", "New pet")

    assert set(refreshed) == {group.group_id}
    assert people.group_asset_ids(group.group_id) == []


@pytest.mark.parametrize("source_kind", ["person", "pet"])
def test_redirected_source_delete_recovery_refreshes_canonical_groups(
    tmp_path, monkeypatch, source_kind
):
    root, people, pets, group = _redirected_source_mutation_library(tmp_path, source_kind)
    original_refresh = FaceRepository.refresh_group_assets
    attempts = 0

    def fail_canonical_group_once(self, group_id):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise OSError("injected redirected group refresh failure")
        return original_refresh(self, group_id)

    with monkeypatch.context() as patcher:
        patcher.setattr(
            FaceRepository,
            "refresh_all_group_assets",
            lambda self: pytest.fail("redirect recovery used a full group refresh"),
        )
        patcher.setattr(FaceRepository, "refresh_group_assets", fail_canonical_group_once)
        with pytest.raises(OSError, match="redirected group refresh"):
            if source_kind == "person":
                people.coordinator.delete_face("FA")
            else:
                pets.delete_detection("DP")

    journal = RecognitionOperationJournal(
        ensure_work_dir(root) / "recognition" / "operations.db"
    )
    assert people.group_asset_ids(group.group_id) == ["shared"]
    assert len(journal.unfinished()) == 1
    if source_kind == "person":
        assert people.coordinator.delete_face("missing-face") is None
    else:
        assert pets.rename_pet("Q", "Updated")
    assert journal.unfinished() == ()
    assert people.group_asset_ids(group.group_id) == []
