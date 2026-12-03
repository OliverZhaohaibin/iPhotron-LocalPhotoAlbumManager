"""Deterministic restore/status/admission failures against disposable SQLite libraries."""

from __future__ import annotations

import multiprocessing
import os
import sqlite3
import threading
from contextlib import closing
from dataclasses import replace
from pathlib import Path

import numpy as np
import pytest
from PIL import Image

from iPhoto.bootstrap.library_recognition_restore import restore_saved_statuses
from iPhoto.bootstrap.library_session import create_headless_library_session
from iPhoto.cache.index_store import get_global_repository
from iPhoto.people.pipeline import DetectedAssetFaces, build_person_records_from_faces
from iPhoto.people.records import FaceRecord, ManualFaceRecord
from iPhoto.pets.index_coordinator import PetSnapshotCommittedError
from iPhoto.pets.pipeline import DetectedAssetPets, build_pet_records_from_detections
from iPhoto.pets.records import PetDetectionRecord
from iPhoto.recognition import restore_snapshot
from iPhoto.utils.hashutils import compute_file_id


def _row(asset="a"):
    return {
        "id": asset,
        "rel": f"{asset}.jpg",
        "media_type": 0,
        "face_status": "pending",
        "pet_status": "pending",
    }


def _detection(kind, asset="a", identity=None):
    common = dict(
        asset_id=asset,
        asset_rel=f"{asset}.jpg",
        box_x=1,
        box_y=2,
        box_w=20,
        box_h=20,
        confidence=0.99,
        embedding=np.asarray([1.0, 0.0, 0.0], dtype=np.float32),
        embedding_dim=3,
        thumbnail_path=None,
        detected_at="2026-01-01",
        image_width=100,
        image_height=100,
    )
    if kind == "pet":
        return PetDetectionRecord(
            detection_id=f"D-{asset}",
            pet_key=f"v2:{asset}",
            pet_id=identity,
            embedding_model="fixture",
            detector_model="fixture",
            species_label="dog",
            **common,
        )
    return FaceRecord(face_id=f"F-{asset}", face_key=f"key:{asset}", person_id=identity, **common)


def _submit(session, kind, asset="a", detections=(), error=None):
    if kind == "pet":
        return session.pets.coordinator.submit_detected_batch(
            [DetectedAssetPets(asset, f"{asset}.jpg", list(detections), error=error)],
            distance_threshold=0.1,
        )
    return session.people.coordinator.submit_detected_batch(
        [DetectedAssetFaces(asset, f"{asset}.jpg", list(detections), error=error)],
        distance_threshold=0.6,
        min_samples=1,
    )


def _repository(session, kind):
    return (session.pets if kind == "pet" else session.people).repository()


def _remove_cache(path):
    for suffix in ("", "-wal", "-shm"):
        Path(str(path) + suffix).unlink(missing_ok=True)


def _returning_status(root, kind, asset="a"):
    assets = get_global_repository(root)
    assets.remove_rows([f"{asset}.jpg"])
    return restore_saved_statuses(root, [_row(asset)], assets)[0][f"{kind}_status"]


@pytest.mark.parametrize("kind", ["pet", "face"])
@pytest.mark.parametrize("replacement_empty", [False, True])
def test_reused_path_preserves_identity_history_after_cache_loss(
    tmp_path, monkeypatch, kind, replacement_empty
):
    assets = get_global_repository(tmp_path)
    assets.write_rows([_row()])
    session = create_headless_library_session(tmp_path)
    try:
        assert _submit(session, kind, detections=[_detection(kind)])
        repo = _repository(session, kind)
        facts = repo.get_all_detections() if kind == "pet" else repo.get_all_faces()
        identity = facts[0].pet_id if kind == "pet" else facts[0].person_id
        service = session.pets if kind == "pet" else session.people
        rename = service.rename_pet if kind == "pet" else service.rename_cluster
        assert rename(identity, "Saved identity")

        assets.append_rows([dict(_row("b"), rel="a.jpg")])
        replacement = [] if replacement_empty else [
            replace(_detection(kind, "b"), asset_rel="a.jpg")
        ]
        if kind == "pet":
            assert service.coordinator.submit_detected_batch(
                [DetectedAssetPets("b", "a.jpg", replacement)], distance_threshold=0.1
            )
        else:
            assert service.coordinator.submit_detected_batch(
                [DetectedAssetFaces("b", "a.jpg", replacement)],
                distance_threshold=0.6,
                min_samples=1,
            )
        with closing(repo.state_repository._connect()) as state:
            table = "restore_pet_detections" if kind == "pet" else "restore_faces"
            assert state.execute(
                f"SELECT 1 FROM {table} WHERE asset_id = 'a'"
            ).fetchone()
        path = repo.db_path
    finally:
        session.shutdown()

    _remove_cache(path)

    def forbid_inference(*args, **kwargs):
        pytest.fail("returning media must reuse its original recognition records")

    monkeypatch.setattr("iPhoto.people.pipeline.FaceClusterPipeline.__init__", forbid_inference)
    monkeypatch.setattr("iPhoto.pets.pipeline.PetClusterPipeline.__init__", forbid_inference)
    session = create_headless_library_session(tmp_path)
    try:
        service = session.pets if kind == "pet" else session.people
        service.prepare_projection_read()
        assets.merge_scan_rows(
            restore_saved_statuses(tmp_path, [dict(_row(), rel="returned.jpg")], assets)
        )
        assert assets.get_rows_by_ids(["a"])["a"][f"{kind}_status"] == "done"
        ids = service.pet_asset_ids(identity) if kind == "pet" else service.cluster_asset_ids(identity)
        assert "a" in ids
        summaries = service.list_pets() if kind == "pet" else service.list_clusters()
        assert any(row.name == "Saved identity" for row in summaries)
    finally:
        session.shutdown()


@pytest.mark.parametrize("kind", ["pet", "face"])
def test_returning_content_reuses_completion_at_replaced_path(tmp_path, kind):
    assets = get_global_repository(tmp_path)
    assets.write_rows([_row()])
    session = create_headless_library_session(tmp_path)
    try:
        assert _submit(session, kind)
        assets.append_rows([dict(_row("b"), rel="a.jpg")])
        assets.merge_scan_rows(restore_saved_statuses(tmp_path, [_row()], assets))
        assert assets.get_rows_by_ids(["a"])["a"][f"{kind}_status"] == "done"
        # A new content ID at the same path cannot inherit A's completion.
        assets.merge_scan_rows(
            restore_saved_statuses(tmp_path, [dict(_row("c"), rel="a.jpg")], assets)
        )
        assert assets.get_rows_by_ids(["c"])["c"][f"{kind}_status"] == "pending"
    finally:
        session.shutdown()


@pytest.mark.parametrize("kind", ["pet", "face"])
def test_active_unchanged_content_does_not_reuse_prior_completion(tmp_path, kind):
    assets = get_global_repository(tmp_path)
    assets.write_rows([_row()])
    session = create_headless_library_session(tmp_path)
    try:
        assert _submit(session, kind)
        update = assets.update_pet_status if kind == "pet" else assets.update_face_status
        update("a", "retry")
        prepared = restore_saved_statuses(tmp_path, [_row()], assets)
        assert prepared[0][f"{kind}_status"] == "pending"
        assert "_recognition_restore" not in prepared[0]
    finally:
        session.shutdown()


@pytest.mark.parametrize("kind", ["pet", "face"])
@pytest.mark.parametrize("status", ["retry", "pending", "failed", "skipped"])
@pytest.mark.parametrize("published_rel", ["a.jpg", "moved/a.jpg"])
def test_prepared_restore_preserves_newer_active_recognition_status(
    tmp_path, kind, status, published_rel
):
    assets = get_global_repository(tmp_path)
    assets.write_rows([_row()])
    session = create_headless_library_session(tmp_path)
    try:
        assert _submit(session, kind)
        assets.remove_rows(["a.jpg"])
        prepared = restore_saved_statuses(tmp_path, [_row()], assets)
        assert prepared[0][f"{kind}_status"] == "done"

        # Another scan publishes the returning copy before the older chunk,
        # then a user retry or a worker status change revokes its completion.
        assets.append_rows([dict(_row(), rel=published_rel)])
        service = session.pets if kind == "pet" else session.people
        assert service.mark_asset_retry("a")
        update = assets.update_pet_status if kind == "pet" else assets.update_face_status
        update("a", status)
        with closing(service.repository().state_repository._connect()) as state:
            assert state.execute(
                "SELECT completed FROM recognition_restore_assets WHERE asset_id = 'a'"
            ).fetchone()[0] == 0

        assets.merge_scan_rows(prepared)

        assert assets.get_rows_by_rels(["a.jpg"])["a.jpg"][f"{kind}_status"] == status
    finally:
        session.shutdown()


@pytest.mark.parametrize("kind", ["pet", "face"])
@pytest.mark.parametrize("replacement_stage", ["before_decode", "during_decode", "during_crop"])
def test_crop_repair_rejects_replaced_source_and_recovers_original(
    tmp_path, monkeypatch, kind, replacement_stage
):
    source = tmp_path / "a.png"
    Image.new("RGB", (100, 100), "red").save(source)
    original = source.read_bytes()
    original_stat = source.stat()
    asset_id = f"as_{compute_file_id(source)}"
    assets = get_global_repository(tmp_path)
    assets.write_rows([
        {"id": asset_id, "rel": source.name, "source_mtime_ns": original_stat.st_mtime_ns}
    ])
    session = create_headless_library_session(tmp_path)
    try:
        repository = _repository(session, kind)
        detection = replace(
            _detection(kind, identity="saved"),
            asset_id=asset_id,
            asset_rel=source.name,
            thumbnail_path="thumbnails/cover.png",
        )
        if kind == "pet":
            repository.replace_all([detection], build_pet_records_from_detections([detection]))
        else:
            repository.replace_all([detection], build_person_records_from_faces([detection]))
        crop = repository.db_path.parent / "thumbnails/cover.png"

        def replace_source():
            Image.new("RGB", (100, 100), "blue").save(source)
            # A preserved mtime must not substitute for checking content.
            os.utime(source, ns=(original_stat.st_atime_ns, original_stat.st_mtime_ns))

        with monkeypatch.context() as patch:
            if replacement_stage == "before_decode":
                replace_source()
            elif replacement_stage == "during_decode":
                from iPhoto.people import image_utils

                load = image_utils.load_image_rgb

                def load_replaced(path):
                    replace_source()
                    return load(path)

                patch.setattr(image_utils, "load_image_rgb", load_replaced)
            else:
                from iPhoto.people import image_utils as face_images
                from iPhoto.pets import image_utils as pet_images

                module = pet_images if kind == "pet" else face_images
                writer_name = "save_pet_thumbnail" if kind == "pet" else "save_face_thumbnail"
                write = getattr(module, writer_name)

                def write_then_replace(*args, **kwargs):
                    result = write(*args, **kwargs)
                    replace_source()
                    return result

                patch.setattr(module, writer_name, write_then_replace)

            assert not session.recognition_queries.repair_cover_thumbnail(crop)
            assert not crop.exists()
            assert not list(crop.parent.glob("tmp*.png"))

        source.write_bytes(original)
        assert session.recognition_queries.repair_cover_thumbnail(crop)
        with Image.open(crop) as repaired:
            assert repaired.convert("RGB").getpixel((0, 0)) == (255, 0, 0)
    finally:
        session.shutdown()


@pytest.mark.parametrize("kind", ["pet", "face"])
def test_crop_repair_uses_verified_duplicate_after_path_replacement(tmp_path, kind):
    source = tmp_path / "a.png"
    duplicate = tmp_path / "z.png"
    Image.new("RGB", (100, 100), "red").save(source)
    duplicate.write_bytes(source.read_bytes())
    asset_id = f"as_{compute_file_id(source)}"
    assets = get_global_repository(tmp_path)
    assets.write_rows([{"id": asset_id, "rel": path.name} for path in (source, duplicate)])
    session = create_headless_library_session(tmp_path)
    try:
        repository = _repository(session, kind)
        detection = replace(
            _detection(kind, identity="saved"),
            asset_id=asset_id,
            asset_rel=source.name,
            thumbnail_path="thumbnails/cover.png",
        )
        if kind == "pet":
            repository.replace_all([detection], build_pet_records_from_detections([detection]))
        else:
            repository.replace_all([detection], build_person_records_from_faces([detection]))
        crop = repository.db_path.parent / "thumbnails/cover.png"
        Image.new("RGB", (100, 100), "blue").save(source)

        assert session.recognition_queries.repair_cover_thumbnail(crop)
        with Image.open(crop) as repaired:
            assert repaired.convert("RGB").getpixel((0, 0)) == (255, 0, 0)
    finally:
        session.shutdown()


@pytest.mark.parametrize("kind", ["pet", "face"])
def test_retry_retains_observations_without_restoring_done(tmp_path, kind):
    assets = get_global_repository(tmp_path)
    assets.write_rows([_row()])
    session = create_headless_library_session(tmp_path)
    try:
        assert _submit(session, kind, detections=[_detection(kind)])
        assets.update_pet_status("a", "pending") if kind == "pet" else assets.update_face_status(
            "a", "pending"
        )
        _submit(session, kind, error="unreadable image")
        repo = _repository(session, kind)
        facts = repo.get_all_detections() if kind == "pet" else repo.get_all_faces()
        assert len(facts) == 1
        if kind == "pet":
            assert facts[0].is_stale
        assert assets.get_rows_by_ids(["a"])["a"][f"{kind}_status"] == "retry"
        assert _returning_status(tmp_path, kind) == "pending"
    finally:
        session.shutdown()


@pytest.mark.parametrize("kind", ["pet", "face"])
def test_terminal_failure_only_batch_revokes_completion_and_keeps_history(tmp_path, kind):
    assets = get_global_repository(tmp_path)
    assets.write_rows([_row()])
    session = create_headless_library_session(tmp_path)
    try:
        assert _submit(session, kind, detections=[_detection(kind)])
        if kind == "pet":
            assets.update_pet_status("a", "pending")
        else:
            assets.update_face_status("a", "pending")
        _submit(session, kind, error="first failure")
        if kind == "pet":
            # The worker removes terminal failures from detected_results and
            # carries them separately; this can be the whole failed batch.
            assert session.pets.coordinator.submit_detected_batch(
                [],
                distance_threshold=0.1,
                failed_asset_ids=("a",),
            )
        else:
            session.people.coordinator.submit_detected_batch(
                [DetectedAssetFaces("a", "a.jpg", [], error="second failure")],
                distance_threshold=0.6,
                min_samples=1,
                attempted_statuses={"a.jpg": "retry"},
            )
        assert assets.get_rows_by_ids(["a"])["a"][f"{kind}_status"] == "failed"
        repo = _repository(session, kind)
        assert len(repo.get_all_detections() if kind == "pet" else repo.get_all_faces()) == 1
        assert _returning_status(tmp_path, kind) == "pending"
    finally:
        session.shutdown()


@pytest.mark.parametrize("kind", ["pet", "face"])
@pytest.mark.parametrize("status", ["retry", "skipped"])
def test_explicit_service_status_revokes_older_completion(tmp_path, kind, status):
    assets = get_global_repository(tmp_path)
    assets.write_rows([_row()])
    session = create_headless_library_session(tmp_path)
    try:
        assert _submit(session, kind, detections=[_detection(kind)])
        service = session.pets if kind == "pet" else session.people
        assert getattr(service, f"mark_asset_{status}")("a")
        assert assets.get_rows_by_ids(["a"])["a"][f"{kind}_status"] == status
        assert not session.recognition_mutations.unfinished()
        assert _returning_status(tmp_path, kind) == "pending"
    finally:
        session.shutdown()


@pytest.mark.parametrize("kind", ["pet", "face"])
def test_explicit_status_recovers_after_durable_revocation_before_asset_write(
    tmp_path, monkeypatch, kind
):
    assets = get_global_repository(tmp_path)
    assets.write_rows([_row()])
    session = create_headless_library_session(tmp_path)
    try:
        assert _submit(session, kind, detections=[_detection(kind)])
        service = session.pets if kind == "pet" else session.people
        port = service.asset_repository
        original = getattr(port, f"update_{kind}_status")

        def fail(*args, **kwargs):
            raise sqlite3.OperationalError("injected status update failure")

        monkeypatch.setattr(port, f"update_{kind}_status", fail)
        with pytest.raises(sqlite3.OperationalError):
            service.mark_asset_retry("a")
        assert session.recognition_mutations.unfinished()
        monkeypatch.setattr(port, f"update_{kind}_status", original)
        assert session.recognition_mutations.recover_pending()
        assert assets.get_rows_by_ids(["a"])["a"][f"{kind}_status"] == "retry"
        assert _returning_status(tmp_path, kind) == "pending"
    finally:
        session.shutdown()


def test_manual_face_and_identity_edits_never_complete_pending_photo(tmp_path):
    assets = get_global_repository(tmp_path)
    assets.write_rows([_row()])
    session = create_headless_library_session(tmp_path)
    try:
        face = ManualFaceRecord(
            "manual", "a", "a.jpg", 1, 2, 20, 20, None, "person", "2026-01-01", 100, 100
        )
        assert session.people.coordinator.add_manual_face(face, person_name="Alice")
        assert session.people.rename_cluster("person", "Alice Renamed")
        assert _returning_status(tmp_path, "face") == "pending"
        assert session.people.repository().state_repository.get_manual_face("manual") is not None
    finally:
        session.shutdown()


@pytest.mark.parametrize("kind", ["pet", "face"])
def test_successful_empty_result_restores_done_after_cache_loss(tmp_path, kind):
    assets = get_global_repository(tmp_path)
    assets.write_rows([_row()])
    session = create_headless_library_session(tmp_path)
    assert _submit(session, kind)
    path = _repository(session, kind).db_path
    session.shutdown()
    _remove_cache(path)
    session = create_headless_library_session(tmp_path)
    try:
        _repository(session, kind).initialize()
        assert _returning_status(tmp_path, kind) == "done"
        with sqlite3.connect(path) as db:
            assert restore_snapshot.projection_ready(db)
    finally:
        session.shutdown()


@pytest.mark.parametrize("legacy_evidence", ["native-only", "ambiguous-v1"])
@pytest.mark.parametrize("kind", ["pet", "face"])
def test_legacy_observations_are_not_completion_evidence(tmp_path, kind, legacy_evidence):
    session = create_headless_library_session(tmp_path)
    repo = _repository(session, kind)
    detection = _detection(kind, identity="saved")
    if kind == "pet":
        repo.replace_all([detection], build_pet_records_from_detections([detection]))
    else:
        repo.replace_all([detection], build_person_records_from_faces([detection]))
    with closing(repo.state_repository._connect()) as state, state:
        if legacy_evidence == "native-only":
            state.execute("DROP TABLE recognition_restore_assets")
        else:
            state.execute(
                "INSERT INTO recognition_restore_assets(asset_id, completed, evidence_version) VALUES ('a', 1, 0)"
            )
    try:
        assert _returning_status(tmp_path, kind) == "pending"
    finally:
        session.shutdown()


def test_generation_retirement_survives_cache_loss_without_losing_identity(tmp_path):
    assets = get_global_repository(tmp_path)
    assets.write_rows([_row("a"), _row("b")])
    session = create_headless_library_session(tmp_path)
    repo = session.pets.repository()
    old = [_detection("pet", asset, "saved") for asset in ("a", "b")]
    repo.replace_all(old, build_pet_records_from_detections(old), completed_asset_ids=("a", "b"))
    assert session.pets.rename_pet("saved", "Miso")
    incoming = replace(
        old[0], detection_id="new-a", pet_id=None, embedding_pipeline_version="embedding-v2"
    )
    assert _submit(session, "pet", detections=[incoming])
    assert assets.get_rows_by_ids(["b"])["b"]["pet_status"] == "pending"
    path = repo.db_path
    with closing(repo.state_repository._connect()) as state:
        assert (
            state.execute("SELECT 1 FROM restore_pet_detections WHERE asset_id = 'b'").fetchone()
            is None
        )
    session.shutdown()
    _remove_cache(path)
    session = create_headless_library_session(tmp_path)
    try:
        repo = session.pets.repository()
        facts = repo.get_all_detections()
        assert [(d.detection_id, d.pet_id, d.embedding_pipeline_version) for d in facts] == [
            ("new-a", "saved", "embedding-v2")
        ]
        assert repo.state_repository.get_profiles_by_ids(["saved"])["saved"].name == "Miso"
        assert _returning_status(tmp_path, "pet", "b") == "pending"
        with sqlite3.connect(path) as db:
            assert db.execute("SELECT asset_id FROM pet_contract_migration_assets").fetchall() == [
                ("b",)
            ]
    finally:
        session.shutdown()


@pytest.mark.parametrize("kind", ["pet", "face"])
def test_new_commit_cannot_overtake_missing_projection(tmp_path, kind):
    assets = get_global_repository(tmp_path)
    assets.write_rows([_row("a"), _row("new")])
    session = create_headless_library_session(tmp_path)
    assert _submit(session, kind, detections=[_detection(kind)])
    path = _repository(session, kind).db_path
    session.shutdown()
    _remove_cache(path)
    session = create_headless_library_session(tmp_path)
    try:
        # No feature reader has run. The long-lived Pet coordinator creates a
        # schema-only database; an attempted scan must leave it unmodified.
        assert _submit(session, kind, "new", [_detection(kind, "new")]) is None
        assert not session.recognition_mutations.projections_ready()
        repo = _repository(session, kind)
        facts = repo.get_all_detections() if kind == "pet" else repo.get_all_faces()
        assert [d.asset_id for d in facts] == ["a"]
        assert _submit(session, kind, "new", [_detection(kind, "new")])
        facts = repo.get_all_detections() if kind == "pet" else repo.get_all_faces()
        assert {d.asset_id for d in facts} == {"a", "new"}
    finally:
        session.shutdown()


@pytest.mark.parametrize("fault_point", ["state_snapshot", "projection_replay", "journal_finalize"])
def test_faults_leave_recoverable_idempotent_projection(tmp_path, monkeypatch, fault_point):
    assets = get_global_repository(tmp_path)
    assets.write_rows([_row()])
    session = create_headless_library_session(tmp_path)
    repo = session.pets.repository()
    if fault_point == "state_snapshot":
        original = restore_snapshot.capture_metadata

        def fail(*args, **kwargs):
            raise sqlite3.OperationalError("injected snapshot failure")

        monkeypatch.setattr(restore_snapshot, "capture_metadata", fail)
        with pytest.raises(PetSnapshotCommittedError):
            _submit(session, "pet", detections=[_detection("pet")])
        with closing(repo.state_repository._connect()) as db:
            assert db.execute("SELECT COUNT(*) FROM restore_pet_detections").fetchone()[0] == 0
            assert db.execute("SELECT COUNT(*) FROM recognition_restore_assets").fetchone()[0] == 0
        monkeypatch.setattr(restore_snapshot, "capture_metadata", original)
    else:
        assert _submit(session, "pet", detections=[_detection("pet")])
        path = repo.db_path
        session.shutdown()
        _remove_cache(path)
        session = create_headless_library_session(tmp_path)
        if fault_point == "projection_replay":
            original = restore_snapshot.restore_projection

            def fail(*args, **kwargs):
                original(*args, **kwargs)
                raise sqlite3.OperationalError("injected after native replay")

            monkeypatch.setattr(restore_snapshot, "restore_projection", fail)
        else:
            original = session.recognition_mutations.transition

            def fail(operation_id, state, **kwargs):
                if state == "finalized":
                    raise sqlite3.OperationalError("injected before journal finalization")
                return original(operation_id, state, **kwargs)

            monkeypatch.setattr(session.recognition_mutations, "transition", fail)
        with pytest.raises(sqlite3.OperationalError):
            session.pets.repository().initialize()
        assert _submit(session, "pet", "new") is None
        monkeypatch.undo()
    session.shutdown()
    for _ in range(2):
        session = create_headless_library_session(tmp_path)
        try:
            assert session.pets.coordinator is not None
            repo = session.pets.repository()
            assert [d.asset_id for d in repo.get_all_detections()] == ["a"]
            assert session.recognition_mutations.recover_pending()
            assert not session.recognition_mutations.unfinished()
            assert _returning_status(tmp_path, "pet") == "done"
        finally:
            session.shutdown()


def test_receipt_recovers_committed_scan_after_runtime_loss_before_finalization(
    tmp_path, monkeypatch
):
    assets = get_global_repository(tmp_path)
    assets.write_rows([_row()])
    session = create_headless_library_session(tmp_path)
    repo = session.pets.repository()
    original = repo._mark_runtime_state_synced

    def fail(*args, **kwargs):
        raise sqlite3.OperationalError("injected after durable state commit")

    # The long-lived coordinator owns its own adapter.
    writer = session.pets.coordinator._repository()
    monkeypatch.setattr(writer, "_mark_runtime_state_synced", fail)
    with pytest.raises(PetSnapshotCommittedError):
        _submit(session, "pet", detections=[_detection("pet")])
    monkeypatch.setattr(writer, "_mark_runtime_state_synced", original)
    session.shutdown()
    _remove_cache(repo.db_path)
    session = create_headless_library_session(tmp_path)
    try:
        assert session.pets.coordinator is not None
        assert session.pets.repository().get_all_detections()[0].asset_id == "a"
        assert session.recognition_mutations.recover_pending()
        assert assets.get_rows_by_ids(["a"])["a"]["pet_status"] == "done"
    finally:
        session.shutdown()


def test_retirement_journal_survives_failed_state_sync_and_cache_loss(tmp_path, monkeypatch):
    assets = get_global_repository(tmp_path)
    assets.write_rows([_row("a"), _row("b")])
    session = create_headless_library_session(tmp_path)
    repo = session.pets.repository()
    old = [_detection("pet", asset, "saved") for asset in ("a", "b")]
    repo.replace_all(old, build_pet_records_from_detections(old), completed_asset_ids=("a", "b"))
    assert session.pets.rename_pet("saved", "Miso")
    original = restore_snapshot.capture_metadata

    def fail(*args, **kwargs):
        raise sqlite3.OperationalError("injected migration state failure")

    monkeypatch.setattr(restore_snapshot, "capture_metadata", fail)
    incoming = replace(
        old[0], detection_id="new-a", pet_id=None, embedding_pipeline_version="embedding-v2"
    )
    with pytest.raises(PetSnapshotCommittedError):
        _submit(session, "pet", detections=[incoming])
    monkeypatch.setattr(restore_snapshot, "capture_metadata", original)
    session.shutdown()
    _remove_cache(repo.db_path)
    session = create_headless_library_session(tmp_path)
    try:
        assert session.pets.coordinator is not None
        repo = session.pets.repository()
        assert not any(d.asset_id == "b" for d in repo.get_all_detections())
        assert session.recognition_mutations.recover_pending()
        assert {row["pet_status"] for row in assets.get_rows_by_ids(["a", "b"]).values()} == {
            "pending"
        }
        assert repo.state_repository.get_profiles_by_ids(["saved"])["saved"].name == "Miso"
        assert _returning_status(tmp_path, "pet", "a") == "pending"
    finally:
        session.shutdown()


def test_detector_migration_does_not_reuse_prior_pipeline_completion(tmp_path):
    session = create_headless_library_session(tmp_path)
    repo = session.pets.repository()
    repo.set_scan_metadata_many(
        {"detector_pipeline_version": "old", "detector_migration_target": "old"}
    )
    assert _submit(session, "pet")
    assert _returning_status(tmp_path, "pet") == "done"
    repo.set_scan_metadata_many(
        {"detector_migration_target": "new", "detector_migration_state": "running"}
    )
    try:
        assert _returning_status(tmp_path, "pet") == "pending"
        assert _submit(session, "pet")
        assert _returning_status(tmp_path, "pet") == "done"
    finally:
        session.shutdown()


def test_partial_runtime_and_ordinary_commit_marker_do_not_prove_readiness(tmp_path):
    session = create_headless_library_session(tmp_path)
    repo = session.pets.repository()
    old = [_detection("pet", asset, "saved") for asset in ("a", "b")]
    repo.replace_all(old, build_pet_records_from_detections(old))
    session.shutdown()
    _remove_cache(repo.db_path)
    session = create_headless_library_session(tmp_path)
    try:
        writer = session.pets.coordinator._repository()
        with (
            closing(writer._connect()) as runtime,
            closing(writer.state_repository._connect()) as state,
            runtime,
        ):
            row = state.execute(
                "SELECT * FROM restore_pet_detections WHERE asset_id = 'a'"
            ).fetchone()
            runtime.execute(
                f"INSERT INTO pet_detections VALUES ({','.join('?' for _ in row)})", tuple(row)
            )
            writer._write_runtime_commit(runtime, "ordinary-marker", {})
            with closing(
                restore_snapshot.open_snapshot_read(
                    writer._connect(), writer.state_repository.db_path, ("pet_detections", "pets")
                )
            ) as read:
                assert {r[0] for r in read.execute("SELECT asset_id FROM pet_detections")} == {
                    "a",
                    "b",
                }
        assert _submit(session, "pet", "new") is None
        assert {d.asset_id for d in session.pets.repository().get_all_detections()} == {"a", "b"}
        assert session.recognition_mutations.projections_ready()
    finally:
        session.shutdown()


def _competing_process(root, queue):
    session = create_headless_library_session(Path(root))
    try:
        queue.put(
            _submit(session, "pet", "competing", [_detection("pet", "competing")]) is not None
        )
    finally:
        session.shutdown()


def test_shutdown_and_interactive_edit_during_restore_are_isolated_across_libraries(
    tmp_path, monkeypatch
):
    root = tmp_path / "first"
    root.mkdir()
    session = create_headless_library_session(root)
    repo = session.pets.repository()
    detection = _detection("pet", identity="saved")
    repo.replace_all([detection], build_pet_records_from_detections([detection]))
    assert session.pets.rename_pet("saved", "Miso")
    session.shutdown()
    _remove_cache(repo.db_path)
    session = create_headless_library_session(root)
    assert session.pets.coordinator is not None
    pets = session.pets
    entered, release = threading.Event(), threading.Event()
    cancelled = threading.Event()
    errors = []
    original = restore_snapshot.restore_projection

    def pause(*args, **kwargs):
        entered.set()
        assert release.wait(10)
        return original(*args, **kwargs)

    monkeypatch.setattr(restore_snapshot, "restore_projection", pause)
    original_shutdown = pets.begin_shutdown

    def signal_shutdown():
        original_shutdown()
        cancelled.set()

    monkeypatch.setattr(pets, "begin_shutdown", signal_shutdown)

    def read():
        try:
            pets.repository().initialize()
        except Exception as exc:
            errors.append(exc)

    reader = threading.Thread(target=read)
    reader.start()
    assert entered.wait(3)
    closer = None
    other = None
    try:
        assert not pets.rename_pet("saved", "Must Not Be Written")
        context = multiprocessing.get_context("spawn")
        queue = context.Queue()
        process = context.Process(target=_competing_process, args=(str(root), queue))
        process.start()
        process.join(6)
        assert not process.is_alive()
        assert process.exitcode == 0
        assert queue.get(timeout=1) is False
        other_root = tmp_path / "second"
        other_root.mkdir()
        other = create_headless_library_session(other_root)
        assert _submit(other, "pet", "other", [_detection("pet", "other")])
        closer = threading.Thread(target=session.shutdown)
        closer.start()
        assert cancelled.wait(2)
    finally:
        release.set()
        reader.join(3)
        if closer is not None:
            closer.join(3)
        else:
            session.shutdown()
        monkeypatch.setattr(restore_snapshot, "restore_projection", original)
        if other is not None:
            assert [d.asset_id for d in other.pets.repository().get_all_detections()] == ["other"]
            other.shutdown()
    assert not reader.is_alive()
    assert closer is not None and not closer.is_alive()
    assert len(errors) == 1 and isinstance(errors[0], restore_snapshot.RestoreCancelledError)
    session = create_headless_library_session(root)
    try:
        repo = session.pets.repository()
        assert [(d.asset_id, d.pet_id) for d in repo.get_all_detections()] == [("a", "saved")]
        assert repo.state_repository.get_profiles_by_ids(["saved"])["saved"].name == "Miso"
        assert not session.recognition_mutations.unfinished()
    finally:
        session.shutdown()


@pytest.mark.parametrize("interrupted_finalize", [False, True])
def test_desktop_foreground_uses_fallback_then_background_can_prepare_cached_reader(
    tmp_path, monkeypatch, interrupted_finalize
):
    from iPhoto.bootstrap.library_session import LibrarySession

    session = create_headless_library_session(tmp_path)
    repo = session.pets.repository()
    detection = _detection("pet", identity="saved")
    repo.replace_all([detection], build_pet_records_from_detections([detection]))
    if interrupted_finalize:
        assert session.recognition_mutations.try_prepare("pet_restore_projection", {})
    session.shutdown()
    if not interrupted_finalize:
        _remove_cache(repo.db_path)

    def forbid_inference(*args, **kwargs):
        raise AssertionError("projection recovery initialized a model")

    monkeypatch.setattr("iPhoto.people.pipeline.FaceClusterPipeline.__init__", forbid_inference)
    monkeypatch.setattr("iPhoto.pets.pipeline.PetClusterPipeline.__init__", forbid_inference)
    session = LibrarySession(tmp_path)
    try:
        repo = session.pets.repository()
        assert [d.asset_id for d in repo.get_all_detections()] == ["a"]
        if interrupted_finalize:
            assert session.recognition_mutations.recovery_pending
        else:
            assert not session.recognition_mutations.projections_ready()
        assert not session.pets.rename_pet("saved", "Blocked")
        errors = []

        def prepare():
            try:
                repo.initialize()
            except Exception as exc:
                errors.append(exc)

        worker = threading.Thread(target=prepare)
        worker.start()
        worker.join(3)
        assert not worker.is_alive() and not errors
        assert session.recognition_mutations.projections_ready()
        assert not session.recognition_mutations.unfinished()
        assert session.pets.rename_pet("saved", "Ready")
    finally:
        session.shutdown()


def test_v1_synced_retirement_marker_repairs_ambiguous_snapshot_before_replay(tmp_path):
    session = create_headless_library_session(tmp_path)
    repo = session.pets.repository()
    old = [_detection("pet", asset, "saved") for asset in ("a", "b")]
    repo.replace_all(old, build_pet_records_from_detections(old))
    with closing(repo.state_repository._connect()) as db:
        obsolete = tuple(
            db.execute("SELECT * FROM restore_pet_detections WHERE asset_id = 'b'").fetchone()
        )
    incoming = replace(
        old[0], detection_id="new-a", pet_id=None, embedding_pipeline_version="embedding-v2"
    )
    assert _submit(session, "pet", detections=[incoming])
    # Reproduce the original PR's already-acknowledged, incomplete replacement.
    with closing(repo.state_repository._connect()) as db, db:
        db.execute(
            f"INSERT INTO restore_pet_detections VALUES ({','.join('?' for _ in obsolete)})",
            obsolete,
        )
    with closing(repo._connect()) as db, db:
        db.execute("DELETE FROM recognition_projection_meta")
        db.execute(
            "UPDATE pet_runtime_commits SET payload_json = json_remove(payload_json, '$.completion_evidence_version')"
        )
    session.shutdown()
    session = create_headless_library_session(tmp_path)
    try:
        repo = session.pets.repository()
        assert [(d.detection_id, d.pet_id) for d in repo.get_all_detections()] == [
            ("new-a", "saved")
        ]
        with closing(repo.state_repository._connect()) as db:
            assert (
                db.execute("SELECT 1 FROM restore_pet_detections WHERE asset_id = 'b'").fetchone()
                is None
            )
    finally:
        session.shutdown()


def test_mid_transaction_projection_failure_rolls_back_native_rows(tmp_path):
    session = create_headless_library_session(tmp_path)
    repo = session.pets.repository()
    detections = [_detection("pet", str(i), "saved") for i in range(300)]
    repo.replace_all(detections, build_pet_records_from_detections(detections))
    session.shutdown()
    _remove_cache(repo.db_path)
    session = create_headless_library_session(tmp_path)
    writer = session.pets.coordinator._repository()

    class FailingConnection(sqlite3.Connection):
        def executemany(self, sql, rows):
            result = super().executemany(sql, rows)
            if sql.startswith('INSERT OR IGNORE INTO "pet_detections"'):
                assert self.execute("SELECT COUNT(*) FROM pet_detections").fetchone()[0] == 256
                raise sqlite3.OperationalError("injected after first native batch")
            return result

    try:
        with (
            closing(sqlite3.connect(writer.db_path, factory=FailingConnection)) as target,
            closing(writer.state_repository._connect()) as saved,
        ):
            target.row_factory = sqlite3.Row
            with pytest.raises(sqlite3.OperationalError):
                restore_snapshot.restore_projection(target, saved, ("pet_detections", "pets"))
            assert target.execute("SELECT COUNT(*) FROM pet_detections").fetchone()[0] == 0
            assert not restore_snapshot.projection_ready(target)
        assert len(session.pets.repository().get_all_detections()) == 300
        assert session.recognition_mutations.projections_ready()
    finally:
        session.shutdown()


@pytest.mark.parametrize("legacy_marker", [False, True])
def test_profile_only_consolidation_persists_owner_and_queue_without_completing_assets(
    tmp_path, legacy_marker
):
    session = create_headless_library_session(tmp_path)
    repo = session.pets.repository()
    detection = _detection("pet", identity="saved")
    repo.replace_all([detection], build_pet_records_from_detections([detection]))
    # Consolidation can update a profile/consume its seed without moving any
    # detections. Its owner scope must still reach the durable projection.
    with closing(repo._connect()) as runtime, runtime:
        runtime.execute("UPDATE pets SET profile_state = 'stable' WHERE pet_id = 'saved'")
    with closing(repo.state_repository._connect()) as state, state:
        state.execute(
            "INSERT INTO restore_pet_clustering_consolidation_queue VALUES ('target', 0, 'saved', '2026-01-01')"
        )
    payload = {
        "operation_id": "profile-only",
        "operation_kind": "pet_cluster_consolidate",
        "affected_pet_ids": ["saved"],
        "changed_asset_ids": [],
    }
    with closing(repo._connect()) as runtime:
        if legacy_marker:
            repo._write_runtime_commit(runtime, "profile-only", payload)
            runtime.execute("UPDATE pet_runtime_commits SET state_synced = 1")
            runtime.execute("DELETE FROM recognition_projection_meta")
            runtime.commit()
        else:
            repo._sync_runtime_state_payload(
                payload,
                repo.get_all_pet_records(),
                repo.get_all_detections(),
                runtime_connection=runtime,
            )
    session.shutdown()
    if legacy_marker:
        session = create_headless_library_session(tmp_path)
        session.pets.repository().initialize()
        session.shutdown()
    _remove_cache(repo.db_path)
    session = create_headless_library_session(tmp_path)
    try:
        restored = session.pets.repository()
        assert restored.get_all_pet_records()[0].profile_state == "stable"
        with closing(restored._connect()) as db:
            assert db.execute("SELECT 1 FROM pet_clustering_consolidation_queue").fetchone() is None
        assert _returning_status(tmp_path, "pet") == "pending"
    finally:
        session.shutdown()
