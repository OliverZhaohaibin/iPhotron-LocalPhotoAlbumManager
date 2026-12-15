from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
pytest.importorskip("PySide6.QtMultimedia")
from PySide6.QtCore import QObject, Signal
from PySide6.QtMultimedia import QMediaPlayer

from iPhoto.application.services.video_preparation_service import (
    PreparedVideo, ResolvedVideoSource, VideoPreparationRequest,
)
from iPhoto.domain.video_metadata import FileRevision, VideoMetadata, VideoOpenPolicy
from iPhoto.gui import windows_video_preload as preload


class _Player(QObject):
    mediaStatusChanged = Signal(object)
    MediaStatus = QMediaPlayer.MediaStatus

    def __init__(self):
        super().__init__()
        self.status = self.MediaStatus.LoadingMedia
        self.setSource = Mock()

    def mediaStatus(self):
        return self.status


class _Video(QObject):
    def __init__(self, owner, source, request, service):
        super().__init__(owner)
        self.source = source
        self.player = _Player()
        self.cancelled = Mock()
        self._status = Mock()
        self.player.mediaStatusChanged.connect(self._status)


@pytest.fixture
def slot(qapp, monkeypatch):
    path = Path("test.mov")
    rev = FileRevision(123, 123, 12, 12, 1)
    policy = VideoOpenPolicy(3000, True)
    source = ResolvedVideoSource("id", path, path, rev, open_policy=policy)
    prepared = PreparedVideo("id", path, path, 123, 123, VideoMetadata(0, 64, 64), {},
                             None, False, False, source_revision=rev, open_policy=policy)
    request = VideoPreparationRequest("id", path, path)
    session = SimpleNamespace(media_preparation=Mock(), epoch=1)
    session.media_preparation.resolve_fast_source.return_value = source
    monkeypatch.setattr(preload, "PreloadedVideo", _Video)
    monkeypatch.setattr(preload, "fast_open_enabled", lambda *args, **kwargs: True)
    owner = preload.WindowsVideoPreload(None, session=lambda: session, epoch=lambda: session.epoch,
                                       writing=lambda _: False)
    owner._grid = Mock()
    owner._descriptor = lambda: request
    yield owner, session, request, prepared
    owner.flush()
    assert owner.pool.waitForDone(2000)
    qapp.processEvents()


@pytest.mark.parametrize("detail", [False, True])
def test_preload_single_owner_after_hover_and_click(qapp, slot, detail):
    owner, session, request, prepared = slot
    owner._hover()
    assert owner.pool.waitForDone(2000)
    qapp.processEvents()
    video = owner._video
    assert video is not None
    owner.press(request)
    assert owner.waiting_for_gesture(prepared)
    if detail:
        index = Mock()
        index.model.return_value.preview_descriptor.return_value = request
        owner._reserve(index)
        owner.cancel_gesture()
    assert owner.take(prepared, detail=not detail) is None
    assert owner.take(prepared, detail=detail) is video
    assert owner.take(prepared, detail=detail) is None
    assert video.prepared is prepared
    session.media_preparation.resolve_fast_source.assert_called_once()
    video.player.setSource.assert_not_called()


@pytest.mark.parametrize("reason", ["epoch", "identity", "selection", "mutation", "expiry"])
def test_discard_waits_for_loader_and_rejects_late_reuse(qapp, slot, reason):
    owner, session, request, prepared = slot
    owner.press(request)
    assert owner.pool.waitForDone(2000)
    qapp.processEvents()
    player = owner._video.player
    if reason == "identity":
        prepared = replace(prepared, source_revision=replace(prepared.source_revision, inode=2))
    elif reason == "epoch":
        session.epoch += 1
    elif reason == "mutation":
        owner.flush()
    elif reason == "expiry":
        owner._expiry.timeout.emit()
    else:
        owner.cancel_gesture()
    assert owner.take(prepared, detail=False) is None
    if reason != "mutation":
        player.setSource.assert_not_called()
        assert owner.busy
        owner.press(request)
        session.media_preparation.resolve_fast_source.assert_called_once()
        player.status = player.MediaStatus.LoadedMedia
        player.mediaStatusChanged.emit(player.status)
        qapp.processEvents()
    assert not owner.busy
    player.setSource.assert_called_once()
    assert player.setSource.call_args.args[0].isEmpty()


def test_hover_cancel_drops_worker_result(qapp, slot):
    owner, _, _, _ = slot
    owner._hover()
    owner.cancel_hover()
    assert owner.pool.waitForDone(2000)
    qapp.processEvents()
    assert not owner.busy


def test_preload_requires_opt_in_and_windows_opengl(monkeypatch):
    monkeypatch.setattr(preload, "windows_early_source_enabled", lambda: True)
    monkeypatch.delenv("QT_MEDIA_BACKEND", raising=False)
    monkeypatch.delenv("IPHOTO_VIDEO_FAST_OPEN", raising=False)
    monkeypatch.delenv("IPHOTO_WINDOWS_VIDEO_PRELOAD", raising=False)
    assert not preload.preload_enabled()
    monkeypatch.setenv("IPHOTO_WINDOWS_VIDEO_PRELOAD", "1")
    assert preload.preload_enabled()
    monkeypatch.setenv("QT_MEDIA_BACKEND", "windows")
    assert not preload.preload_enabled()
    monkeypatch.setenv("QT_MEDIA_BACKEND", "ffmpeg")
    monkeypatch.setattr(preload, "windows_early_source_enabled", lambda: False)
    assert not preload.preload_enabled()


def test_old_drain_callback_does_not_clear_new_retirement(qapp, slot):
    owner, _, request, _ = slot
    owner.press(request)
    assert owner.pool.waitForDone(2000)
    qapp.processEvents()
    player = owner._video.player
    owner.cancel()
    player.status = player.MediaStatus.LoadedMedia
    player.mediaStatusChanged.emit(player.status)
    owner.flush()
    newer = _Video(owner, None, request, None)
    owner.retire(newer)
    qapp.processEvents()
    newer.player.setSource.assert_not_called()
    assert owner.busy


def test_replacing_session_while_worker_result_is_queued_never_opens_player(qapp, slot):
    owner, session, _, _ = slot
    owner._hover()
    assert owner.pool.waitForDone(2000)
    session.media_preparation = Mock()
    qapp.processEvents()
    assert not owner.busy
