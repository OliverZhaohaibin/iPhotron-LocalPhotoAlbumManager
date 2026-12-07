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
