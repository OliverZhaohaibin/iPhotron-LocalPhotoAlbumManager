from pathlib import Path
from threading import Event

import pytest
from PySide6.QtTest import QTest

from iPhoto.application.services.video_preparation_service import VideoPreparationDeferred, VideoPreparationRequest
from iPhoto.gui.preview_preparation import PreviewPreparationScheduler, PreviewToken


@pytest.mark.parametrize("action", ["cancel", "promote_first", "defer_first"])
def test_deferred_press_only_retries_after_confirmation(qapp, action):
    scheduler = PreviewPreparationScheduler()
    token = PreviewToken(1, 1, "clip")
    request = VideoPreparationRequest("clip", Path("/clip.mov"), Path("/clip.mov"))
    attempts, ready, errors = [], [], []

    class Service:
        def prepare(self, request, *, cancelled):
            attempts.append(request.speculative)
            if request.speculative:
                raise VideoPreparationDeferred
            return request.asset_id

    scheduler.ready.connect(lambda _, result: ready.append(result))
    scheduler.failed.connect(lambda _, error: errors.append(error))
    scheduler.request(token, request, Service(), foreground=False)
    assert scheduler._pool.waitForDone(2000)
    if action == "promote_first":
        scheduler.promote(token)
    qapp.processEvents()
    if action != "promote_first":
        assert attempts == [True] and not ready and not errors
        if action == "cancel":
            scheduler.cancel()
        scheduler.promote(token)
    assert scheduler._pool.waitForDone(2000)
    qapp.processEvents()
    assert attempts == ([True] if action == "cancel" else [True, False])
    assert ready == ([] if action == "cancel" else ["clip"])
    assert not errors
    scheduler.shutdown()


def test_latest_request_bypasses_one_stalled_speculation_and_discards_old_result(qapp):
    entered, release = Event(), Event()

    class Service:
        def prepare(self, request, *, cancelled):
            if request.asset_id == "old":
                entered.set()
                assert release.wait(3)
            if cancelled():
                raise InterruptedError()
            return request.asset_id

    scheduler = PreviewPreparationScheduler(workers=2)
    results = []
    scheduler.ready.connect(lambda token, value: results.append((token, value)))
    service = Service()
    old, new = PreviewToken(1, 1, "old"), PreviewToken(1, 2, "new")
    scheduler.request(old, VideoPreparationRequest("old", Path("/old"), Path("/old")), service)
    assert entered.wait(1)
    scheduler.request(new, VideoPreparationRequest("new", Path("/new"), Path("/new")), service)
    try:
        for _ in range(100):
            qapp.processEvents()
            if results:
                break
            QTest.qWait(5)
        assert results == [(new, "new")]
        assert len(scheduler._running) <= 2
    finally:
        release.set()
        scheduler.shutdown()
        assert scheduler._pool.waitForDone(3000)
        qapp.processEvents()


def test_pending_queue_keeps_only_latest_and_shutdown_drops_delivery(qapp):
    release = Event()

    class Service:
        def prepare(self, request, *, cancelled):
            assert release.wait(3)
            return request.asset_id

    scheduler = PreviewPreparationScheduler(workers=1)
    results = []
    scheduler.ready.connect(lambda *_args: results.append(1))
    for i in range(100):
        token = PreviewToken(1, i + 1, str(i))
        scheduler.request(token, VideoPreparationRequest(str(i), Path("/v"), Path("/v")), Service())
    assert len(scheduler._running) == 1
    assert scheduler._pending[0].request_generation == 100
    scheduler.shutdown()
    release.set()
    assert scheduler._pool.waitForDone(3000)
    qapp.processEvents()
    assert not results


def test_mouse_press_reserves_foreground_lane_until_promoted(qapp):
    release, entered = Event(), Event()

    class Service:
        def prepare(self, request, *, cancelled):
            if request.asset_id == "old":
                entered.set()
                assert release.wait(3)
            return request.asset_id

    scheduler = PreviewPreparationScheduler(workers=2)
    old, new = PreviewToken(1, 1, "old"), PreviewToken(1, 2, "new")
    request = lambda name: VideoPreparationRequest(name, Path("/v"), Path("/v"))
    scheduler.request(old, request("old"), Service(), foreground=False)
    assert entered.wait(1)
    scheduler.request(new, request("new"), Service(), foreground=False)
    assert len(scheduler._running) == 1 and scheduler._pending[0] == new
    scheduler.promote(new)
    assert len(scheduler._running) == 2 and scheduler._pending is None
    release.set()
    scheduler.shutdown()
    assert scheduler._pool.waitForDone(3000)
    qapp.processEvents()


def test_shader_byte_warmup_keeps_first_shader_load_off_gui_disk_path(qapp, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from iPhoto.gui.shader_data import shader_bytes, warm_preview_shaders, _SHADER_DIR
    from iPhoto.gui.ui.widgets.video_renderer_widget import _load_shader

    shader_bytes.cache_clear()
    with ThreadPoolExecutor(1) as pool:
        pool.submit(warm_preview_shaders, adjusted=False, backend="metal").result()
    monkeypatch.setattr(
        Path, "read_bytes", lambda *_: (_ for _ in ()).throw(AssertionError("GUI shader I/O"))
    )
    assert _load_shader(_SHADER_DIR / "video_renderer.vert.qsb").isValid()
    shader_bytes.cache_clear()


def test_opengl_shader_warmup_and_gui_use_identical_path_keys(qapp, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from iPhoto.gui.shader_data import shader_bytes, warm_preview_shaders
    from iPhoto.gui.ui.widgets.gl_shader_manager import _load_shader_source
    shader_bytes.cache_clear()
    with ThreadPoolExecutor(1) as pool:
        pool.submit(warm_preview_shaders, adjusted=True, backend="opengl").result()
    def forbidden(*args, **kwargs):
        raise AssertionError("GUI shader source read/resolve")
    monkeypatch.setattr(Path, "read_bytes", forbidden)
    monkeypatch.setattr(Path, "resolve", forbidden)
    assert "main" in _load_shader_source("gl_image_viewer.vert")
    assert "main" in _load_shader_source("gl_image_viewer.frag")


def test_fast_video_gate_preserves_other_backends_and_opt_out(monkeypatch):
    from types import SimpleNamespace
    from iPhoto.gui import video_open

    path = Path("original.MOV")
    for option in ("QT_MEDIA_BACKEND", "IPHOTO_VIDEO_FAST_OPEN", "IPHOTO_PREVIEW_BACKEND",
                   "IPHOTO_WINDOWS_THREADED_PREVIEW"):
        monkeypatch.delenv(option, raising=False)
    for platform in ("win32", "darwin"):
        monkeypatch.setattr(video_open, "sys", SimpleNamespace(platform=platform))
        assert video_open.fast_open_enabled(path)
        assert video_open.fast_open_enabled(path, preview=True)
        assert not video_open.fast_open_enabled(Path("clip.mkv"))
    monkeypatch.setenv("IPHOTO_PREVIEW_BACKEND", "raster")
    assert video_open.fast_open_enabled(path)
    assert not video_open.fast_open_enabled(path, preview=True)
    monkeypatch.setenv("IPHOTO_VIDEO_FAST_OPEN", "0")
    assert not video_open.fast_open_enabled(path)
    monkeypatch.delenv("IPHOTO_VIDEO_FAST_OPEN")
    monkeypatch.setenv("QT_MEDIA_BACKEND", "darwin")
    assert not video_open.fast_open_enabled(path)
    monkeypatch.setenv("QT_MEDIA_BACKEND", "ffmpeg")
    monkeypatch.setattr(video_open, "sys", SimpleNamespace(platform="linux"))
    assert not video_open.fast_open_enabled(path)


def test_failed_originals_are_bounded_and_versioned(monkeypatch):
    from collections import OrderedDict
    from iPhoto.domain.video_metadata import FileRevision
    from iPhoto.gui import video_open

    memory = OrderedDict()
    monkeypatch.setattr(video_open, "probe_failures", memory)
    path = Path("original.mov")
    for n in range(129):
        video_open.remember_probe_failure(video_open.probe_key(path, FileRevision(10, 20, n, 2, 1)))
    assert len(memory) == 128
    assert video_open.probe_key(path, FileRevision(10, 20, 0, 2, 1)) not in memory
    assert video_open.probe_key(path, FileRevision(10, 20, 128, 2, 1)) in memory
    assert video_open.probe_key(path, FileRevision(10, 20, 128, 2, 3)) not in memory
