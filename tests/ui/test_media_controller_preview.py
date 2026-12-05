from pathlib import Path
from unittest.mock import Mock

from PySide6.QtTest import QSignalSpy
from iPhoto.gui.ui.media import media_controller as module


def test_preview_file_url_never_stats_or_reads_entire_video(qapp, monkeypatch):
    player, audio = Mock(), Mock()
    monkeypatch.setattr(module, "QMediaPlayer", lambda _parent: player)
    monkeypatch.setattr(module, "QAudioOutput", lambda _parent: audio)
    controller = module.MediaController()
    monkeypatch.setattr(Path, "stat", Mock(side_effect=AssertionError("GUI stat")))
    monkeypatch.setattr(Path, "read_bytes", Mock(side_effect=AssertionError("GUI full read")))
    controller.load(Path("/video.mov"), allow_memory_cache=False)
    assert player.setSource.call_args.args[0].toLocalFile() == "/video.mov"
    player.setSourceDevice.assert_not_called()
    assert controller._memory_data is None and controller._memory_buffer is None
    controller.unload(release_video_output=True)
    player.stop.assert_not_called()


def test_error_from_retired_source_cannot_stop_next_preview(qapp, monkeypatch):
    player, audio = Mock(), Mock()
    monkeypatch.setattr(module, "QMediaPlayer", lambda _parent: player)
    monkeypatch.setattr(module, "QAudioOutput", lambda _parent: audio)
    controller = module.MediaController()
    errors = QSignalSpy(controller.errorOccurred)
    controller.load(Path("/a.mov"), allow_memory_cache=False)
    old = controller._error_handler
    controller.load(Path("/b.mov"), allow_memory_cache=False)
    old(object(), "old failure")
    assert errors.count() == 0
    current = controller._error_handler
    current(object(), "current failure")
    assert errors.count() == 1
    controller.unload(release_video_output=True)
    current(object(), "late current failure")
    assert errors.count() == 1
