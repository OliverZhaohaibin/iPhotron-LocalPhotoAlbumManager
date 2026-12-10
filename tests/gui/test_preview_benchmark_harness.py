from types import SimpleNamespace
from unittest.mock import Mock

from PySide6.QtCore import QObject, Signal

from iPhoto.gui.preview_benchmark_harness import PreviewBenchmarkHarness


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
    )
    PreviewBenchmarkHarness._raster_painted(harness, item, observe_reveal=False)
    assert harness._presented_frames == 1
    harness._first_raster_frame.assert_not_called()


def test_benchmark_rejects_pretrim_and_unknown_trim_frame_times():
    from iPhoto.gui.preview_benchmark_harness import frame_matches_trim
    frame = Mock()
    for pts, expected in [(985000, False), (1001667, True), (-1, False), (2500000, False)]:
        frame.startTime.return_value = pts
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
