from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from iPhoto.domain.recognition_status import (
    RecognitionScanStatusCode as Code,
)
from iPhoto.domain.recognition_status import (
    scan_completion_status,
)
from iPhoto.library.workers import face_scan_worker, pet_scan_worker
from iPhoto.recognition.restore_snapshot import ProjectionNotReadyError


@pytest.mark.parametrize(
    ("counts", "expected"),
    [
        ({}, Code.COMPLETED),
        ({"done": 10}, Code.COMPLETED),
        ({"pending": 1}, Code.QUEUED),
        ({"retry": 1}, Code.ASSET_RETRY),
        ({"failed": 1}, Code.ASSET_FAILED),
        ({"failed": 1, "retry": 2}, Code.ASSET_FAILED),
    ],
)
def test_completion_reports_current_remaining_work(counts, expected):
    assert scan_completion_status(counts).code == expected


def _worker(kind, tmp_path, monkeypatch):
    service = SimpleNamespace(coordinator=object(), asset_repository=SimpleNamespace())
    if kind == "face":
        monkeypatch.setattr(face_scan_worker, "resolve_face_model_dir", lambda _root: tmp_path)
        monkeypatch.setattr(face_scan_worker, "face_model_override_dir", lambda: None)
        monkeypatch.setattr(face_scan_worker, "FaceClusterPipeline", lambda **_: SimpleNamespace())
        service.asset_repository.count_by_face_status = dict
        worker = face_scan_worker.FaceScanWorker(tmp_path, people_service=service)
    else:
        monkeypatch.delenv("IPHOTO_PET_SCAN_DISABLED", raising=False)
        monkeypatch.setattr(pet_scan_worker, "PetClusterPipeline", lambda **_: SimpleNamespace())
        monkeypatch.setattr(pet_scan_worker.time, "sleep", lambda _: None)
        service.asset_repository.count_by_pet_status = dict
        worker = pet_scan_worker.PetScanWorker(tmp_path, pet_service=service)
        for name in (
            "_prepare_detector_migration",
            "_prepare_clustering_pipeline",
            "_cleanup_stale_thumbnail_staging",
            "_mark_backfill_complete_if_drained",
        ):
            monkeypatch.setattr(worker, name, Mock())
        monkeypatch.setattr(worker, "_has_pending_clustering_consolidation", lambda: False)
    worker.finish_input()
    monkeypatch.setattr(worker, "_prime_pending_rows", lambda: None)
    monkeypatch.setattr(worker, "_top_up_pending_rows", lambda: None)
    return worker


@pytest.mark.parametrize("kind", ["face", "pet"])
def test_successful_retry_does_not_retain_a_batch_warning(tmp_path, monkeypatch, kind):
    worker = _worker(kind, tmp_path, monkeypatch)
    batches = iter([[{"id": "first"}], [{"id": "second"}], []])
    monkeypatch.setattr(worker, "_next_batch", lambda: next(batches))
    calls = []

    def process(*_):
        calls.append(True)
        if len(calls) == 1:
            worker._emit_status(Code.ASSET_RETRY)
        return True

    monkeypatch.setattr(worker, "_process_batch", process)
    messages = []
    worker.statusChanged.connect(messages.append)
    worker.run()

    assert len(calls) == 2
    assert Code.ASSET_RETRY in [message.code for message in messages]
    assert messages[-1].code == Code.COMPLETED


def test_projection_wait_is_recovering_and_clears_before_completion(tmp_path, monkeypatch):
    worker = _worker("pet", tmp_path, monkeypatch)
    monkeypatch.setattr(
        worker,
        "_prepare_detector_migration",
        Mock(
            side_effect=[ProjectionNotReadyError("preparing saved data"), None],
        ),
    )
    monkeypatch.setattr(worker, "_process_batch", Mock(return_value=True))
    batches = iter([[{"id": "first"}], []])
    monkeypatch.setattr(worker, "_next_batch", lambda: next(batches))
    messages = []
    worker.statusChanged.connect(messages.append)

    worker.run()

    codes = [message.code for message in messages]
    assert Code.RECOVERING in codes
    assert Code.UNAVAILABLE not in codes
    assert codes[-2:] == [Code.SCANNING, Code.COMPLETED]


def test_invalid_pet_override_is_not_reported_as_a_missing_shared_package(tmp_path, monkeypatch):
    from iPhoto.pets import pipeline

    configured = tmp_path / "configured models"
    artifact = configured / "detector/yolox_nano_coco.onnx"
    artifact.parent.mkdir(parents=True)
    artifact.write_bytes(b"invalid custom model")
    monkeypatch.setenv("IPHOTO_PET_MODEL_DIR", str(configured))
    monkeypatch.setattr(pipeline, "installed_recognition_model_roots", lambda: ())
    monkeypatch.setattr(pipeline, "user_pet_model_cache_dir", lambda: tmp_path / "cache")
    monkeypatch.setattr(pipeline, "bundled_pet_model_dir", lambda: tmp_path / "bundle")
    with pytest.raises(pipeline.PetModelUnavailableError) as failure:
        pipeline.resolve_pet_model_path(Path("detector/yolox_nano_coco.onnx"))

    assert failure.value.reason == "invalid_override"
    assert artifact.read_bytes() == b"invalid custom model"
    worker = _worker("pet", tmp_path, monkeypatch)
    statuses, downloads = [], []
    worker.statusChanged.connect(statuses.append)
    worker.modelUnavailable.connect(downloads.append)

    worker._report_unavailable(failure.value)

    assert statuses[-1].code == Code.INVALID_MODEL_OVERRIDE
    assert str(artifact) in statuses[-1].reason
    assert downloads == []
