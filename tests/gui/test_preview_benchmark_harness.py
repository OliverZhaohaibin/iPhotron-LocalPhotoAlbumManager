from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from PySide6.QtCore import QObject, Signal

from iPhoto.gui.preview_benchmark_harness import PreviewBenchmarkHarness, _native_gpu_preview_run, match_desktop_video


class _Area(QObject):
    mediaFirstFrameReady = Signal(int)
    surfaceFrameSubmitted = Signal(int, int)

    def __init__(self):
        super().__init__()
        self.begin_load = Mock()
        self._queue_video_frame = Mock()


def test_current_harness_waits_for_window_reveal_instead_of_content_submission():
    area = _Area()
    window = SimpleNamespace(
        mediaPresented=Mock(),
        _rhi_popup=SimpleNamespace(_video_area=area),
        _request_generation=4,
        _using_rhi_popup=True,
    )
    harness = SimpleNamespace(
        _observe_raster=Mock(),
        connected_areas=set(),
        _first_frame=Mock(),
        _frame=Mock(),
        _desktop=None,
        plan={},
    )
    PreviewBenchmarkHarness._observe_area(harness, window)
    area.mediaFirstFrameReady.emit(4)
    harness._first_frame.assert_not_called()
    PreviewBenchmarkHarness._window_presented(harness, window, 3)
    harness._first_frame.assert_not_called()
    PreviewBenchmarkHarness._window_presented(harness, window, 4)
    harness._first_frame.assert_called_once_with(area)
    area.surfaceFrameSubmitted.emit(4, 7)
    harness._frame.assert_called_once_with(area, 7)


def test_desktop_video_requires_distinguishable_pixels_and_an_uncoalesced_sample():
    thumbnail, first, unknown = (24,) * 15, (125,) * 15, (60,) * 15
    thumbnail_frame = (110.0, 1, thumbnail)
    assert match_desktop_video([thumbnail_frame, (130, 1, first)], first, reveal_ms=120) == ("verified", 130)
    assert match_desktop_video([thumbnail_frame, (130, 2, first)], first, reveal_ms=120) == ("coalesced_frames", None)
    assert match_desktop_video([(110, 1, first), (130, 1, first)], first, reveal_ms=120) == (
        "no_distinct_pre_reveal_pixels", None,
    )
    assert match_desktop_video([thumbnail_frame, (130, 1, unknown), (140, 1, first)], first, reveal_ms=120) == (
        "different_frame_seen_first", None,
    )


def test_harness_keeps_older_baseline_first_frame_observation():
    area = _Area()
    window = SimpleNamespace(_rhi_popup=SimpleNamespace(_video_area=area))
    harness = SimpleNamespace(
        _observe_raster=Mock(),
        connected_areas=set(),
        _first_frame=Mock(),
        _frame=Mock(),
    )
    PreviewBenchmarkHarness._observe_area(harness, window)
    area.mediaFirstFrameReady.emit(4)
    harness._first_frame.assert_called_once_with(area)


def test_baseline_instrumentation_without_preparation_features(qapp, tmp_path, monkeypatch):
    from iPhoto.utils import ffmpeg

    for name in ("_probe_video_metadata_pyav", "_probe_video_header_cached", "clear_indexed_video_facts"):
        monkeypatch.delattr(ffmpeg, name)
    window = SimpleNamespace(_native_size_probe_cache={"old": (100, 100)})
    runtime = QObject()
    runtime._preview_controller = SimpleNamespace(_preview_window=window, _resolve_preview_window=lambda: window)
    grid = SimpleNamespace(
        verticalScrollBar=Mock(), model=Mock(), _press_timer=Mock(), _on_long_press_timeout=Mock(),
    )
    runtime._window = SimpleNamespace(ui=SimpleNamespace(grid_view=grid))
    harness = PreviewBenchmarkHarness(qapp, runtime, tmp_path / "plan.json", tmp_path / "runtime.json")
    try:
        harness._instrument()
        harness._clear_probe_caches()
        assert not window._native_size_probe_cache
        grid._press_timer.timeout.connect.assert_called_once_with(harness._trigger)
    finally:
        for restore in reversed(harness.restores):
            restore()


@pytest.mark.parametrize("gpu", [True, False])
def test_baseline_hold_requires_visible_active_tool(gpu):
    popup = Mock()
    window = Mock(_using_rhi_popup=gpu, _rhi_popup=popup)
    harness = SimpleNamespace(
        grid=SimpleNamespace(_long_press_active=True),
        controller=SimpleNamespace(_preview_window=window),
    )
    host = popup if gpu else window
    host.isVisible.return_value = True
    assert PreviewBenchmarkHarness._preview_still_active(harness)
    host.isVisible.return_value = False
    assert not PreviewBenchmarkHarness._preview_still_active(harness)


def test_harness_reads_owned_timestamps_without_importing_decoder_types():
    from iPhoto.gui.preview_benchmark_harness import frame_matches_trim

    frame = SimpleNamespace(pts_us=950_000, end_pts_us=1_010_000)
    assert frame_matches_trim(frame, 1000, 2000)
    assert not frame_matches_trim(frame, 1100, 2000)


def test_raster_paint_statistics_do_not_start_hold_before_window_reveal():
    frame = Mock()
    frame.isValid.return_value = True
    frame.startTime.return_value = 10
    item = Mock()
    item.videoSink.return_value.videoFrame.return_value = frame
    harness = SimpleNamespace(
        active={},
        _intermediate=False,
        last_serial=None,
        _presented_frames=0,
        generation=1,
        _first_raster_frame=Mock(),
        _observed_renderers=set(),
    )
    PreviewBenchmarkHarness._raster_painted(harness, item, observe_reveal=False)
    assert harness._presented_frames == 1
    harness._first_raster_frame.assert_not_called()
    assert not _native_gpu_preview_run("windows", "win32", harness._observed_renderers)


@pytest.mark.parametrize(("qt_platform", "system_platform", "renderers", "expected"), [
    ("windows", "win32", set(), False),
    ("windows", "win32", {("raster_qgraphics", "Qt graphics video item", "")}, False),
    ("windows", "win32", {("opengl", "Radeon", "DiscreteDevice")}, True),
    ("windows", "win32", {("opengl", "Radeon", "DiscreteDevice"),
                         ("raster_qgraphics", "Qt graphics video item", "")}, False),
    ("windows", "win32", {("direct3d11", "Radeon", "DiscreteDevice")}, False),
    ("xcb", "linux", {("opengl", "llvmpipe", "UnknownDevice")}, False),
    ("xcb", "linux", {("opengl", "Driver reports CPU", "CpuDevice")}, False),
    ("xcb", "linux", {("opengl", "unknown", "")}, False),
    ("cocoa", "darwin", {("metal", "Apple M2", "IntegratedDevice")}, True),
    ("offscreen", "win32", {("opengl", "Radeon", "DiscreteDevice")}, False),
])
def test_native_gpu_evidence_requires_the_target_renderer(qt_platform, system_platform, renderers, expected):
    assert _native_gpu_preview_run(qt_platform, system_platform, renderers) is expected


def test_benchmark_rejects_pretrim_and_unknown_trim_frame_times():
    from iPhoto.gui.preview_benchmark_harness import frame_matches_trim
    frame = Mock()
    for start, end, expected in [
        (968_000, 1_000_000, False),
        (985_000, 1_017_000, True),
        (985_000, -1, False),
        (1_001_667, 1_034_000, True),
        (-1, -1, False),
        (2_500_000, 2_532_000, False),
    ]:
        frame.startTime.return_value = start
        frame.endTime.return_value = end
        assert frame_matches_trim(frame, 1000, 2500) is expected
    frame.startTime.return_value = -1
    assert frame_matches_trim(frame, 0, 2500)


def test_bound_method_instrumentation_does_not_keep_qobjects_alive():
    import weakref
    from iPhoto.gui.preview_benchmark_harness import _weak_method
    class Target(QObject):
        def operation(self):
            return 7
    target = Target()
    reference = weakref.ref(target)
    original = _weak_method(target.operation)
    assert original()() == 7
    del target
    assert reference() is None and original() is None


def test_area_wrappers_and_submission_signals_do_not_form_a_self_cycle():
    import weakref
    area = _Area()
    reference = weakref.ref(area)
    window = SimpleNamespace(mediaPresented=Mock(), _rhi_popup=SimpleNamespace(_video_area=area))
    harness = SimpleNamespace(_observe_raster=Mock(), connected_areas=weakref.WeakSet(),
                              _first_frame=Mock(), _frame=Mock())
    PreviewBenchmarkHarness._observe_area(harness, window)
    window._rhi_popup = None
    del area
    assert reference() is None
