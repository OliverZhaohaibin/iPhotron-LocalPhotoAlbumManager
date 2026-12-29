from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

pytest.importorskip("PySide6", reason="PySide6 is required for the benchmark harness")

from iPhoto.gui import detail_benchmark_harness as harness_module
from iPhoto.gui.detail_benchmark_harness import (
    PackagedDetailBenchmarkHarness,
    _BenchmarkItem,
)


def _snapshot(path: Path, generation: int) -> object:
    return SimpleNamespace(
        transaction=SimpleNamespace(
            generation=generation,
            source_identity=SimpleNamespace(path=path),
        )
    )


def test_rapid_switch_ignores_initial_presentation_until_final_transaction() -> None:
    initial = Path("/benchmark/a.jpg")
    middle = Path("/benchmark/b.jpg")
    harness = PackagedDetailBenchmarkHarness.__new__(PackagedDetailBenchmarkHarness)
    harness._active = _BenchmarkItem(
        path=initial,
        category="jpeg-hot",
        scenario="rapid-switch",
        switch_paths=(middle, initial),
    )
    harness._active_final_transaction = None
    harness._timeout = Mock()
    harness._run_post_present_scenario = Mock(return_value=0)

    with patch.object(harness_module.QTimer, "singleShot") as single_shot:
        # The initial A may be GPU-resident and present before B→A is dispatched.
        harness._on_presented(_snapshot(initial, 10))
        assert not harness._timeout.stop.called
        single_shot.assert_not_called()

        harness._active_final_transaction = (initial, 12)
        harness._on_presented(_snapshot(middle, 11))
        harness._on_presented(_snapshot(initial, 10))
        assert not harness._timeout.stop.called
        single_shot.assert_not_called()

        harness._on_presented(_snapshot(initial, 12))

    harness._timeout.stop.assert_called_once_with()
    harness._run_post_present_scenario.assert_called_once_with(harness._active)
    single_shot.assert_called_once_with(0, harness._complete_active)


@pytest.mark.parametrize("cache_group", ["hot", "cold"])
def test_video_open_hints_follow_cache_group_on_every_repetition(tmp_path, cache_group):
    item = _BenchmarkItem(tmp_path / "ordinary.mp4", "video", cache_group)
    harness = PackagedDetailBenchmarkHarness.__new__(PackagedDetailBenchmarkHarness)
    harness._runtime = Mock()
    harness._runtime._gallery_store.find_dto_by_path.return_value = SimpleNamespace(is_video=True)
    playback = harness._runtime._playback
    playback._normal_video_hints = {}
    hint = (item.path, ("mtime", 12, 4))
    for _ in range(2):
        playback._normal_video_hints[hint] = None
        harness._prepare_cache_group(item)
        assert (hint in playback._normal_video_hints) == (cache_group == "hot")


def test_cold_video_preserves_live_still_cache_and_returns_to_gallery(tmp_path):
    item = _BenchmarkItem(tmp_path / "late.mov", "video-heavy-cold", "cold", "gallery-open")
    harness = PackagedDetailBenchmarkHarness.__new__(PackagedDetailBenchmarkHarness)
    harness._runtime = Mock()
    harness._runtime._gallery_store.find_dto_by_path.return_value = SimpleNamespace(is_video=True)
    harness._runtime._detail_vm._request_generation = 1
    harness._active = item
    harness._interval_ms = 25
    harness._completed = 0
    harness._library_root = tmp_path
    harness._prepare_cache_group(item)
    harness._runtime._playback._player_view.clear_frame_cache.assert_not_called()
    with patch.object(harness_module.QTimer, "singleShot") as schedule:
        harness._complete_active()
        harness._runtime._detail_vm.back_to_gallery.assert_called_once_with()
        schedule.assert_called_once_with(25, harness._dispatch_next)
