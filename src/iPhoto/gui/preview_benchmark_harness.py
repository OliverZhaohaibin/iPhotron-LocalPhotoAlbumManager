"""Opt-in native long-press benchmark, also usable as baseline instrumentation."""

from __future__ import annotations

import json
import os
import platform
import subprocess
import sys
import threading
import time
import weakref
from collections import deque
from pathlib import Path

from PySide6.QtCore import QStandardPaths, QAbstractEventDispatcher, QEvent, QObject, QPoint, QPointF, QTimer, Qt, qVersion
from PySide6.QtGui import QCursor, QMouseEvent
from PySide6.QtTest import QTest

from iPhoto.gui.detail_profile import emit_detail_event
from iPhoto.gui.ui.models.roles import Roles


_RASTER_RENDERER = ("raster_qgraphics", "Qt graphics video item", "")


def process_counters() -> tuple[float, int | None]:
    """Logical process reads include Windows cache hits, not just device transfers."""
    cpu = time.process_time() * 1000
    if sys.platform == "win32":
        import ctypes

        counts = (ctypes.c_ulonglong * 6)()
        if ctypes.windll.kernel32.GetProcessIoCounters(ctypes.c_void_p(-1), ctypes.byref(counts)):
            return cpu, counts[3]
    return cpu, None


def counter_delta(before) -> dict:
    cpu, reads = process_counters()
    delta = {"process_cpu_ms": round(cpu - before[0], 3)}
    if reads is not None and before[1] is not None:
        delta["process_read_bytes"] = reads - before[1]
    return delta


def event(stage, generation, **details):
    emit_detail_event(
        "preview_benchmark_" + stage,
        generation=generation,
        workflow="long_press_preview",
        **details,
    )


def frame_matches_trim(frame, trim_in_ms: int, trim_out_ms: int) -> bool:
    pts, end = _frame_times(frame)
    if pts < 0:
        return trim_in_ms == 0
    overlaps_start = pts >= trim_in_ms * 1000 or end > trim_in_ms * 1000
    overlaps_end = trim_out_ms <= trim_in_ms or pts < trim_out_ms * 1000
    return overlaps_start and overlaps_end


def _is_owned_frame(frame) -> bool:
    # The baseline has only QVideoFrame. Keep the optional threaded decoder
    # and its frame type out of the instrumentation patch.
    return isinstance(getattr(frame, "pts_us", None), int) and isinstance(getattr(frame, "end_pts_us", None), int)


def _frame_times(frame) -> tuple[int, int]:
    if _is_owned_frame(frame):
        return frame.pts_us, frame.end_pts_us
    return frame.startTime(), frame.endTime()


def _native_gpu_preview_run(qt_platform, system_platform, renderers) -> bool:
    if not renderers or qt_platform in ("offscreen", "minimal"):
        return False
    expected_backend = "metal" if system_platform == "darwin" else "opengl"
    software_markers = (
        "software", "null", "llvmpipe", "softpipe", "swiftshader", "lavapipe",
        "basic render", "gdi generic",
    )
    return all(
        backend == expected_backend
        and device.strip().lower() not in ("", "unknown")
        and device_type != "CpuDevice"
        and not any(marker in device.lower() for marker in software_markers)
        for backend, device, device_type in renderers
    )


def _weak(value):
    try:
        return weakref.ref(value)
    except TypeError:
        return lambda: value  # Lightweight non-QObject test seams.


def _weak_method(method):
    owner = getattr(method, "__self__", None)
    if isinstance(owner, QObject):
        owner_ref = weakref.ref(owner)
        function = getattr(method, "__func__", None) or getattr(type(owner), method.__name__)
        def resolve():
            target = owner_ref()
            return function.__get__(target, type(target)) if target is not None else None
        return resolve
    return lambda: method


def match_desktop_video(frames, signature, *, reveal_ms: float, tolerance: int = 8):
    """Verify a distinguishable first desktop frame, or explain the missing observation."""
    def matches(rgb):
        return all(abs(value - expected) <= tolerance for value, expected in zip(rgb, signature, strict=True))

    before = [rgb for stamp, _, rgb in frames if stamp < reveal_ms - 1]
    if not before:
        return "no_pre_reveal_pixels", None
    if any(matches(rgb) for rgb in before):
        return "no_distinct_pre_reveal_pixels", None
    observed_before = set(before)
    for stamp, accumulated, rgb in frames:
        if stamp < reveal_ms - 1:
            continue
        if matches(rgb):
            return ("verified", stamp) if accumulated == 1 else ("coalesced_frames", None)
        if rgb not in observed_before:
            return "different_frame_seen_first", None
    return "video_signature_missing", None


class _DesktopScanline:
    def __init__(self, executable: str, region: tuple[int, int, int], diagnostics: Path):
        self.frames = deque(maxlen=256)
        self._lock = threading.Lock()
        self.ready = threading.Event()
        with diagnostics.open("wb") as diagnostics_file:
            self.process = subprocess.Popen(
                [executable, *map(str, region), "--pixels"], stdout=subprocess.PIPE,
                stderr=diagnostics_file, creationflags=subprocess.CREATE_NO_WINDOW,
            )
        self.reader = threading.Thread(target=self._read, name="preview-benchmark-desktop", daemon=True)
        self.reader.start()

    def _read(self):
        for line in self.process.stdout:
            parts = line.split()
            if len(parts) != 17:
                continue
            try:
                frame = float(parts[0]) * 1000, int(parts[1]), tuple(map(int, parts[2:]))
            except ValueError:
                continue
            with self._lock:
                self.frames.append(frame)
            self.ready.set()

    def between(self, start_ms, end_ms):
        with self._lock:
            return [frame for frame in self.frames if start_ms <= frame[0] <= end_ms]

    def close(self):
        if self.process.poll() is None:
            self.process.kill()
        self.process.wait(timeout=3)
        self.reader.join(timeout=1)
        self.process.stdout.close()


def _native_window_rect(window):
    from ctypes import byref, windll
    from ctypes.wintypes import HWND, RECT

    handle = window.windowHandle()
    rect = RECT()
    if handle is not None and windll.user32.GetWindowRect(HWND(int(handle.winId())), byref(rect)):
        return rect.left, rect.top, rect.right, rect.bottom
    return None


def _windows_process_sampler():
    import ctypes
    from ctypes import wintypes

    class MemoryCounters(ctypes.Structure):
        _fields_ = [("size", wintypes.DWORD), ("faults", wintypes.DWORD)] + [
            (name, ctypes.c_size_t) for name in (
                "peak_working_set", "working_set", "peak_paged_pool", "paged_pool",
                "peak_nonpaged_pool", "nonpaged_pool", "pagefile", "peak_pagefile", "private_usage",
            )
        ]

    kernel = ctypes.windll.kernel32
    handle = wintypes.HANDLE(-1)
    memory = MemoryCounters()
    memory.size = ctypes.sizeof(memory)
    counts = (ctypes.c_ulonglong * 6)()
    handles = wintypes.DWORD()
    previous_cpu, previous_time = time.process_time(), time.monotonic()

    def sample():
        nonlocal previous_cpu, previous_time
        cpu, wall = time.process_time(), time.monotonic()
        values = {"cpu_percent": 100 * (cpu - previous_cpu) / max(wall - previous_time, 1e-6)}
        previous_cpu, previous_time = cpu, wall
        if kernel.K32GetProcessMemoryInfo(handle, ctypes.byref(memory), memory.size):
            values["rss_bytes"] = memory.working_set
            values["private_bytes"] = memory.private_usage
        if kernel.GetProcessHandleCount(handle, ctypes.byref(handles)):
            values["handles"] = handles.value
        if kernel.GetProcessIoCounters(handle, ctypes.byref(counts)):
            values["io_read_bytes"], values["io_write_bytes"] = counts[3], counts[4]
        return values

    return sample


def _windows_gpu_counters():
    import ctypes
    from ctypes import wintypes

    class CounterValue(ctypes.Union):
        _fields_ = [("large", ctypes.c_longlong), ("real", ctypes.c_double)]

    class CounterItem(ctypes.Structure):
        _fields_ = [("name", wintypes.LPWSTR), ("status", wintypes.DWORD), ("value", CounterValue)]

    pdh = ctypes.WinDLL("pdh")
    query = wintypes.HANDLE()
    if pdh.PdhOpenQueryW(None, 0, ctypes.byref(query)):
        return None
    counters = {}
    for key, path in (
        ("gpu_dedicated_bytes", r"\GPU Process Memory(*)\Dedicated Usage"),
        ("gpu_shared_bytes", r"\GPU Process Memory(*)\Shared Usage"),
        ("gpu_engine_percent", r"\GPU Engine(*)\Utilization Percentage"),
    ):
        counter = wintypes.HANDLE()
        if not pdh.PdhAddEnglishCounterW(query, ctypes.c_wchar_p(path), 0, ctypes.byref(counter)):
            counters[key] = counter
    if not counters:
        pdh.PdhCloseQuery(query)
        return None
    process_prefix = f"pid_{os.getpid()}_"
    pdh.PdhCollectQueryData(query)

    def sample():
        if pdh.PdhCollectQueryData(query):
            return {}
        values = {}
        for key, counter in counters.items():
            size, count = wintypes.DWORD(), wintypes.DWORD()
            engine = key == "gpu_engine_percent"
            number_format = 0x200 if engine else 0x400  # PDH_FMT_DOUBLE / PDH_FMT_LARGE
            pdh.PdhGetFormattedCounterArrayW(counter, number_format, ctypes.byref(size), ctypes.byref(count), None)
            if not size.value or size.value > 2**20:
                continue
            buffer = ctypes.create_string_buffer(size.value)
            if pdh.PdhGetFormattedCounterArrayW(counter, number_format, ctypes.byref(size), ctypes.byref(count), buffer):
                continue
            for item in (CounterItem * count.value).from_buffer(buffer):
                if item.status not in (0, 1) or not item.name or not item.name.startswith(process_prefix):
                    continue
                value = item.value.real if engine else item.value.large
                values[key] = values.get(key, 0) + value
                if engine and "engtype_VideoDecode" in item.name:
                    values["gpu_video_decode_percent"] = values.get("gpu_video_decode_percent", 0) + value
                if engine and "engtype_Copy" in item.name:
                    values["gpu_copy_percent"] = values.get("gpu_copy_percent", 0) + value
        return values

    return sample, lambda: pdh.PdhCloseQuery(query)


class PreviewBenchmarkHarness(QObject):
    def __init__(self, app, runtime, plan_path, metadata_path):
        super().__init__(runtime)
        self.app, self.runtime = app, runtime
        self.plan_path, self.metadata_path = plan_path, metadata_path
        self.grid = runtime._window.ui.grid_view
        self.controller = runtime._preview_controller
        self.queue = []
        self.active = None
        self.generation = 0
        self.presented = False
        self._releasing = False
        self._input_cancelled = False
        self.failures = 0
        self.completed = 0
        self.attempts = 0
        self.connected_areas = weakref.WeakSet()
        self.connected_items = weakref.WeakSet()
        self.connected_windows = weakref.WeakSet()
        self.in_trigger = False
        self.io_counts = {}
        self._intermediate = False
        self.restores = []
        self.backend = "unknown"
        self.device = "unknown"
        self._observed_renderers = set()
        self._stop = threading.Event()
        self._heartbeat = QTimer(self)
        self._heartbeat.setInterval(16)
        self._heartbeat.setTimerType(Qt.TimerType.PreciseTimer)
        self._heartbeat.timeout.connect(self._heartbeat_tick)
        self._expected_tick = time.perf_counter() + 0.016

        self.timeout = QTimer(self)
        self.timeout.setSingleShot(True)
        self.timeout.timeout.connect(self._sample_timeout)
        self.gui_task_started = None
        self._finishing = False
        self._scan_settled = False
        self._press_attempts = 0
        self._input_started = False
        self._cursor_ready_target = None
        self._desktop = None
        self._press_ms = self._reveal_ms = None
        self._opacity_request_ms = None
        self._desktop_rect = None
        self.app.aboutToQuit.connect(self._unexpected_quit)

    def start(self):
        try:
            self.app.setQuitOnLastWindowClosed(False)
            self.plan = json.loads(self.plan_path.read_text())
            self.root = Path(self.plan["library_root"])
            samples = self.plan["samples"]
            self.queue = [
                dict(item)
                for _ in range(max(1, int(self.plan.get("repetitions", 30))))
                for item in samples
            ]
            self.samples = [
                {
                    "category": str(s.get("category", "unknown")),
                    "cache_group": str(s.get("cache_group", "hot")),
                    "scenario": str(s.get("scenario", "open")),
                }
                for s in samples
            ]
            self.hold_ms = max(100, int(self.plan.get("hold_ms", 2500)))
            self._instrument()
            self._start_resources()
            self._expected_tick = time.perf_counter() + 0.016
            self._heartbeat.start()
            self.runtime.gallery.open_album_from_path(
                self.root,
                on_opened=lambda: QTimer.singleShot(100, self._next),
                on_failed=lambda _: self._finish("library_unavailable", 2),
            )
        except Exception as exc:
            self._finish("invalid_plan:" + type(exc).__name__, 2)

    def _instrument(self):
        cancelled = getattr(self.grid, "previewPreparationCancelled", None)
        if cancelled is not None:
            cancelled.connect(self._gesture_cancelled)
        self.grid.verticalScrollBar().valueChanged.connect(
            lambda value: event("gesture_scroll", self.generation, value=value)
            if self.active is not None and self._input_started else None)
        self.grid.model().modelAboutToBeReset.connect(
            lambda: event("gesture_model_reset", self.generation) if self.active is not None else None)
        self.grid._press_timer.timeout.disconnect(self.grid._on_long_press_timeout)
        self.grid._press_timer.timeout.connect(self._trigger)
        for name in ("stat", "resolve", "read_bytes", "open"):
            original = getattr(Path, name)

            def measured(path, *args, _name=name, _original=original, **kwargs):
                if self.in_trigger and threading.current_thread() is threading.main_thread():
                    kind = (
                        "shader_" + _name
                        if path.suffix.lower() in {".qsb", ".vert", ".frag"}
                        else _name
                    )
                    self.io_counts[kind] = self.io_counts.get(kind, 0) + 1
                return _original(path, *args, **kwargs)

            setattr(Path, name, measured)
            self.restores.append(lambda n=name, f=original: setattr(Path, n, f))
        from iPhoto.utils import ffmpeg

        from iPhoto.gui.ui.media.media_controller import MediaController

        original_load = MediaController.load

        def load_media(owner, *args, **kwargs):
            result = original_load(owner, *args, **kwargs)
            if self.active is not None and not self._intermediate:
                event("source_set", self.generation, backend="raster")
            return result

        MediaController.load = load_media
        self.restores.append(lambda: setattr(MediaController, "load", original_load))
        original_probe = ffmpeg.probe_media

        def probe(*args, **kwargs):
            generation = self.generation
            header_only = not kwargs.get("find_stream_info", True)
            event("probe", generation, gui=threading.current_thread() is threading.main_thread(), header_only=header_only)
            started = time.perf_counter()
            try:
                return original_probe(*args, **kwargs)
            finally:
                stage = "ffprobe_header_end" if header_only else "ffprobe_full_end"
                event(stage, generation, duration_ms=(time.perf_counter() - started) * 1000)

        ffmpeg.probe_media = probe
        self.restores.append(lambda: setattr(ffmpeg, "probe_media", original_probe))
        from iPhoto.bootstrap.library_edit_service import LibraryEditService

        if hasattr(ffmpeg, "_probe_video_metadata_pyav"):
            self._time_observed_call(ffmpeg, "_probe_video_metadata_pyav", "pyav_probe_end")
        self._time_observed_call(LibraryEditService, "describe_adjustments", "sidecar_end")
        resolver_ref = _weak_method(self.controller._resolve_preview_window)
        owner_ref = weakref.ref(self)

        def resolve():
            resolver = resolver_ref()
            owner = owner_ref()
            if resolver is None or owner is None:
                return None
            window = resolver()
            window_ref = weakref.ref(window)
            if window not in owner.connected_windows:
                owner.connected_windows.add(window)
                presented = getattr(window, "mediaPresented", None)
                if presented is not None:
                    presented.connect(lambda generation: owner_ref()._window_presented(window_ref(), generation)
                        if owner_ref() is not None and window_ref() is not None else None)
                ensure = getattr(window, "_ensure_rhi_popup", None)
                if ensure is not None:
                    ensure_ref = _weak_method(ensure)
                    def ensure_popup(*args, **kwargs):
                        callback = ensure_ref()
                        if callback is None:
                            return
                        result = callback(*args, **kwargs)
                        live, target = owner_ref(), window_ref()
                        if live is not None and target is not None:
                            live._observe_area(target)
                        return result
                    window._ensure_rhi_popup = ensure_popup
                for name in ("show_preview", "show_prepared"):
                    original = getattr(window, name, None)
                    if original is None:
                        continue
                    original_ref = _weak_method(original)
                    def show(*args, _ref=original_ref, **kwargs):
                        callback = _ref()
                        if callback is None:
                            return
                        result = callback(*args, **kwargs)
                        live, target = owner_ref(), window_ref()
                        if live is not None and target is not None:
                            live._observe_area(target)
                        return result
                    setattr(window, name, show)
            owner._observe_area(window)
            return window

        self.controller._resolve_preview_window = resolve
        self.restores.append(lambda: setattr(self.controller, "_resolve_preview_window", resolver_ref()))
        dispatcher = QAbstractEventDispatcher.instance()
        dispatcher.awake.connect(self._awake)
        dispatcher.aboutToBlock.connect(self._blocked)

    def _time_observed_call(self, owner, name, stage):
        original = getattr(owner, name)

        def timed(*args, **kwargs):
            generation = self.generation
            started = time.perf_counter()
            try:
                return original(*args, **kwargs)
            finally:
                event(stage, generation, duration_ms=(time.perf_counter() - started) * 1000)

        setattr(owner, name, timed)
        self.restores.append(lambda: setattr(owner, name, original))

    def _gesture_cancelled(self):
        if self.active is None or not self._input_started:
            return
        point = self.grid.viewport().mapFromGlobal(QCursor.pos())
        from PySide6.QtWidgets import QApplication
        event("gesture_cancelled", self.generation,
              cursor_inside=self.grid.viewport().rect().contains(point),
              same_index=self.grid._pressed_index is not None and self.grid.indexAt(point) == self.grid._pressed_index,
              distance=(point - self.grid._press_pos).manhattanLength() if self.grid._press_pos is not None else None,
              mouse_buttons=QApplication.mouseButtons().value,
              timer_active=self.grid._press_timer.isActive(),
              long_press_active=self.grid._long_press_active)
        if (not self._finishing and not self._releasing and not self._input_cancelled and not self._intermediate
                and not self.presented and self.active.get("scenario", "open") != "cancel"
                and QApplication.mouseButtons() & Qt.MouseButton.LeftButton):
            self._input_cancelled = True
            generation = self.generation
            event("unexpected_input_cancel", generation)
            QTimer.singleShot(0, self, lambda: self._release() if generation == self.generation else None)

    def _sample_timeout(self):
        if self.active is not None and self._input_started and not self._releasing:
            event("sample_timeout", self.generation)
            self.timeout.start()
            self._release()
        else:
            self._finish("timeout", 2)

    def _observe_area(self, window):
        self._observe_raster(window)
        popup = getattr(window, "_rhi_popup", None)
        area = getattr(popup, "_video_area", None)
        if area is None or area in self.connected_areas:
            return
        self.connected_areas.add(area)
        owner_ref, area_ref = _weak(self), _weak(area)
        if getattr(self, "plan", {}).get("desktop_timestamp_exe"):
            opacity_ref = _weak_method(popup.setWindowOpacity)

            def set_opacity(value):
                owner, callback = owner_ref(), opacity_ref()
                if callback is None:
                    return
                if value == 1.0 and owner is not None and owner._desktop is not None and owner._input_started:
                    owner._opacity_request_ms = time.perf_counter() * 1000
                return callback(value)

            popup.setWindowOpacity = set_opacity
        begin_ref = _weak_method(area.begin_load)

        def load(*args, **kwargs):
            callback = begin_ref()
            if callback is None:
                return
            result = callback(*args, **kwargs)
            owner = owner_ref()
            if owner is not None and owner.active is not None and not owner._intermediate:
                event("source_set", owner.generation)
            return result

        area.begin_load = load
        queue_ref = _weak_method(area._queue_video_frame)

        def queued(frame, *args, **kwargs):
            owner, child, callback = owner_ref(), area_ref(), queue_ref()
            if child is None or callback is None:
                return
            current = kwargs.get("generation", child._media_generation) == child._media_generation
            if (owner is not None and owner.active is not None and not owner._intermediate
                    and current and child._accept_video_frames
                    and frame is not None and frame.isValid()
                    and frame_matches_trim(frame, getattr(child, "_trim_in_ms", 0), getattr(child, "_trim_out_ms", 0))
                    and not (getattr(child, "_preview_primed", False) and not getattr(child, "_preview_activated", False))):
                owner._record_decoded(frame)
            return callback(frame, *args, **kwargs)

        area._queue_video_frame = queued
        threaded_ref = _weak_method(getattr(area, "accept_threaded_preview_frame", None))

        def copied(frame, generation):
            owner, child, callback = owner_ref(), area_ref(), threaded_ref()
            if child is None or callback is None:
                return
            if (
                owner is not None and owner.active is not None and not owner._intermediate
                and generation == child._detail_request_generation and child._accept_video_frames
            ):
                owner._record_decoded(frame)
            return callback(frame, generation)

        if threaded_ref() is not None:
            area.accept_threaded_preview_frame = copied
        if getattr(window, "mediaPresented", None) is None:
            area.mediaFirstFrameReady.connect(lambda _g: owner_ref()._first_frame(area_ref())
                if owner_ref() is not None and area_ref() is not None else None)
        area.surfaceFrameSubmitted.connect(lambda _g, serial: owner_ref()._frame(area_ref(), serial)
            if owner_ref() is not None and area_ref() is not None else None)

    def _record_decoded(self, frame):
        owned = _is_owned_frame(frame)
        if self.active is None or self._intermediate or frame is None or (not owned and not frame.isValid()):
            return
        timestamp, _ = _frame_times(frame)
        if timestamp != self._last_decoded_timestamp:
            self._decoded_frames += 1
            self._last_decoded_timestamp = timestamp
        event("decoded_frame", self.generation, pts_us=timestamp)
        if not self.format_recorded:
            self.format_recorded = True
            fmt = frame.format if owned else frame.surfaceFormat()
            event(
                "frame_format",
                self.generation,
                pixel_format=fmt.pixelFormat().name,
                handle_type="owned_planes" if owned else frame.handleType().name,
                transfer=fmt.colorTransfer().name,
            )

    def _observe_raster(self, window):
        frame = getattr(window, "_frame", None)
        if frame is None:
            return
        item = frame.video_item()
        if item in self.connected_items:
            return
        self.connected_items.add(item)
        item.videoSink().videoFrameChanged.connect(self._record_decoded)
        painted = getattr(item, "framePainted", None)
        if painted is not None:
            owner_ref, item_ref = _weak(self), _weak(item)
            observe = getattr(window, "mediaPresented", None) is None
            painted.connect(lambda: owner_ref()._raster_painted(item_ref(), observe_reveal=observe)
                if owner_ref() is not None and item_ref() is not None else None)
        else:
            # The baseline graphics item predates the paint acknowledgement.
            cls = type(item)
            original = cls.paint

            def paint(owner, *args, **kwargs):
                result = original(owner, *args, **kwargs)
                self._raster_painted(owner)
                return result

            cls.paint = paint
            self.restores.append(lambda: setattr(cls, "paint", original))

    def _window_presented(self, window, generation):
        if generation != window._request_generation:
            return
        if getattr(window, "_using_rhi_popup", False):
            if self._desktop is not None or (sys.platform == "win32" and self.plan.get("capture_frames")):
                self._reveal_ms = self._opacity_request_ms or time.perf_counter() * 1000
                self._desktop_rect = _native_window_rect(window._rhi_popup)
                event("desktop_popup_rect", self.generation, rect=self._desktop_rect)
            area = window._rhi_popup._video_area
            frame = getattr(area, "_last_presented_video_frame", None)
            if _is_owned_frame(frame) or (frame is not None and frame.isValid()):
                trim_in = getattr(area, "_trim_in_ms", 0)
                trim_out = getattr(area, "_trim_out_ms", 0)
                pts, end = _frame_times(frame)
                event(
                    "visible_content", self.generation,
                    pts_us=pts, end_pts_us=end,
                    trim_in_ms=trim_in, trim_out_ms=trim_out,
                    trim_verified=frame_matches_trim(frame, trim_in, trim_out),
                )
            self._first_frame(area)
            if getattr(self, "plan", {}).get("capture_frames"):
                sample = self.generation
                def capture_first():
                    if self.active is not None and self.generation == sample and self.presented:
                        surface = area._surface_stack.currentWidget()
                        surface.grabFramebuffer().save(str(self.metadata_path.parent / f"first-{sample:04d}.png"))
                QTimer.singleShot(0, capture_first)
        else:
            self._first_raster_frame()

    def _first_raster_frame(self):
        if self.active is None or self._intermediate or not self._input_started:
            return
        self._observed_renderers.add(_RASTER_RENDERER)
        if self.presented:
            return
        self.presented = True
        self.backend, self.device, _ = _RASTER_RENDERER
        event("raster_presented", self.generation, backend=self.backend)
        QTimer.singleShot(self.hold_ms, self._release)

    def _raster_painted(self, item, *, observe_reveal=True):
        if self.active is None or self._intermediate:
            return
        frame = item.videoSink().videoFrame()
        if not frame.isValid():
            return
        self._observed_renderers.add(_RASTER_RENDERER)
        stamp = frame.startTime()
        if stamp == self.last_serial:
            return
        self.last_serial = stamp
        self._presented_frames += 1
        event("frame_presented", self.generation, serial=stamp)
        if observe_reveal:
            self._first_raster_frame()

    def _trigger(self):
        if self.active is None:
            return
        if self._intermediate:
            self.grid._on_long_press_timeout()
            return
        event("trigger", self.generation)
        started = time.perf_counter()
        self.in_trigger = True
        try:
            self.grid._on_long_press_timeout()
        finally:
            self.in_trigger = False
            event(
                "gui_prepare",
                self.generation,
                duration_ms=(time.perf_counter() - started) * 1000,
                io_counts=dict(self.io_counts),
            )
        window = getattr(self.controller, "_preview_window", None)
        if window is not None:
            popup = getattr(window, "_rhi_popup", None)
            if window.isVisible() or (
                popup is not None and popup.isVisible() and popup.windowOpacity() > 0.0
            ):
                event("popup_visible", self.generation)
            self._observe_area(window)

    def _next(self):
        if self.active is not None:
            return
        library = self.runtime._context.library
        if not self._scan_settled:
            if getattr(library, "_current_scanner_worker", None) is not None:
                QTimer.singleShot(100, self._next)
            else:
                self._scan_settled = True
                QTimer.singleShot(300, self._next)
            return
        if not self.queue:
            self._finish(
                "complete" if not self.failures else "scenario_failures",
                0 if not self.failures else 2,
            )
            return
        item = self.queue[0]
        path = self.root / str(item["path"])
        row = self.runtime._gallery_store.row_for_path(path)
        if row is None:
            self.attempts += 1
            if self.attempts > 300:
                self._finish("asset_not_indexed", 2)
                return
            QTimer.singleShot(100, self._next)
            return
        self.attempts = 0
        self.queue.pop(0)
        self.active = item
        self.generation += 1
        self.presented = False
        self._releasing = False
        self._input_cancelled = False
        self.last_serial = None
        self._last_decoded_timestamp = None
        self._decoded_frames = 0
        self._presented_frames = 0
        self.format_recorded = False
        self.io_counts = {}
        self._switch_queue = list(item.get("switch_paths", []))
        self._intermediate = bool(self._switch_queue)
        self._press_attempts = 0
        self._input_started = False
        self._press_ms = self._reveal_ms = None
        self._opacity_request_ms = None
        self._desktop_rect = None
        self._current_path = path
        self._cursor_ready_target = None
        self.index = self.grid.model().index(int(row), 0)
        self.grid.scrollTo(self.index)
        if item.get("cache_group") == "cold":
            self._clear_probe_caches()
        self._before_hover = process_counters()
        self._start_desktop(item)
        self.timeout.start(15000 + self.hold_ms)
        QTimer.singleShot(50, self._press)

    def _clear_probe_caches(self):
        from iPhoto.utils import ffmpeg

        ffmpeg._probe_video_rotation_info_cached.cache_clear()
        header_cache = getattr(ffmpeg, "_probe_video_header_cached", None)
        if header_cache is not None:
            header_cache.cache_clear()
        clear_indexed = getattr(ffmpeg, "clear_indexed_video_facts", None)
        if clear_indexed is not None:
            clear_indexed()
        window = getattr(self.controller, "_preview_window", None)
        size_cache = getattr(window, "_native_size_probe_cache", None)
        if size_cache is not None:
            size_cache.clear()

    def _start_desktop(self, item):
        config = item.get("desktop_probe")
        executable = self.plan.get("desktop_timestamp_exe")
        if sys.platform != "win32" or not executable or config is None:
            return
        try:
            self._desktop = _DesktopScanline(
                executable, tuple(config["region"]), self.metadata_path.parent / f"dxgi-{self.generation:04d}.log",
            )
        except OSError:
            event("desktop_validation", self.generation, status="helper_unavailable")

    def _press(self):
        if self.active is None:
            return
        probe = self._desktop
        if (probe is not None and not probe.ready.is_set() and probe.process.poll() is None
                and self._press_attempts < 20):
            self._press_attempts += 1
            QTimer.singleShot(50, self._press)
            return
        rect = self.grid.visualRect(self.index)
        actual = self.index.data(Roles.ABS) if self.index.isValid() else None
        playable = bool(self.index.data(Roles.IS_VIDEO) or self.index.data(Roles.IS_LIVE))
        if not actual or Path(actual) != self._current_path or not playable or not rect.isValid():
            self._press_attempts += 1
            if self._press_attempts > 100:
                self._finish("visible_row_not_ready", 2)
                return
            row = self.runtime._gallery_store.row_for_path(self._current_path)
            if row is not None:
                self.index = self.grid.model().index(int(row), 0)
                self.grid.scrollTo(self.index)
            QTimer.singleShot(100, self._press)
            return
        self.position = QPointF(rect.center())
        cursor_target = self.grid.viewport().mapToGlobal(self.position.toPoint())
        if self._cursor_ready_target != cursor_target:
            self._cursor_ready_target = cursor_target
            dwell = 0 if self._intermediate else max(0, int(self.active.get("hover_ms", 0)))
            if dwell:
                blank = self.grid.viewport().rect().bottomRight() - QPoint(5, 5)
                QTest.mouseMove(self.grid.viewport(), blank, 0)
                self.app.sync()
            QCursor.setPos(cursor_target)
            if dwell:
                # Windows can coalesce a round trip to the same tile underneath
                # a parked popup. Dispatch the final move through the viewport too.
                self.app.sendEvent(self.grid.viewport(), QMouseEvent(
                    QEvent.Type.MouseMove, self.position, QPointF(cursor_target),
                    Qt.NoButton, Qt.NoButton, Qt.NoModifier,
                ))
            # Benchmark input only: drain the platform's cursor-warp events
            # before holding a button. Otherwise a delayed move from the prior
            # tile becomes an artificial drag cancellation during the next press.
            # Only the optional dwell can trigger production hover preloading.
            self.app.sync()
            QTimer.singleShot(dwell, self._press)
            return
        if not self._intermediate:
            event(
                "sample_started",
                self.generation,
                category=str(self.active.get("category", "unknown")),
                cache_group=str(self.active.get("cache_group", "hot")),
                platform=sys.platform,
                scenario=str(self.active.get("scenario", "open")),
                hover_ms=int(self.active.get("hover_ms", 0)),
            )
            event("press", self.generation)
        else:
            event("rapid_press", self.generation)
        self._input_started = True
        started = time.perf_counter()
        self._press_ms = started * 1000
        self.in_trigger = True
        try:
            self._mouse(QEvent.Type.MouseButtonPress, Qt.MouseButton.LeftButton)
        finally:
            self.in_trigger = False
        event("gui_press", self.generation, duration_ms=(time.perf_counter() - started) * 1000)
        generation = getattr(self.controller, "_generation", None)
        if not self._intermediate and generation is not None:
            event("request_bound", self.generation, request_generation=generation)
        if self._intermediate:
            QTimer.singleShot(int(self.active.get("switch_ms", 70)), self._switch)
        elif self.active.get("scenario") == "cancel":
            QTimer.singleShot(30, self._cancel_gesture)

    def _cancel_gesture(self):
        target = self.position.toPoint()
        target.setX(target.x() + 10)
        QTest.mouseMove(self.grid.viewport(), target, 0)
        self._release()

    def _switch(self):
        # Drag cancellation suppresses normal click navigation for a short hold.
        target = self.position.toPoint()
        target.setX(target.x() + 10)
        QTest.mouseMove(self.grid.viewport(), target, 0)
        self._mouse(QEvent.Type.MouseButtonRelease, Qt.MouseButton.NoButton)
        relative = self._switch_queue.pop(0)
        self._current_path = self.root / relative
        self._cursor_ready_target = None
        row = self.runtime._gallery_store.row_for_path(self._current_path)
        if row is None:
            self._finish("switch_asset_not_indexed", 2)
            return
        self._intermediate = bool(self._switch_queue)
        self.index = self.grid.model().index(int(row), 0)
        self.grid.scrollTo(self.index)
        QTimer.singleShot(10, self._press)

    def _mouse(self, kind, buttons):
        # QTest updates Qt's button state. Sending QMouseEvent directly leaves
        # QApplication.mouseButtons() empty and incorrectly cancels macOS popups.
        method = QTest.mousePress if kind == QEvent.Type.MouseButtonPress else QTest.mouseRelease
        method(
            self.grid.viewport(),
            Qt.MouseButton.LeftButton,
            Qt.KeyboardModifier.NoModifier,
            self.position.toPoint(),
            0,
        )

    def _first_frame(self, area):
        if self.active is None or self.presented or self._intermediate or not self._input_started:
            return
        self.presented = True
        surface = area._surface_stack.currentWidget()
        self.backend = surface.render_backend_name()
        self.device = "unknown"
        device_type = ""
        try:
            driver_info = surface.rhi().driverInfo()
            self.device = bytes(driver_info.deviceName).decode(errors="replace")
            device_type = driver_info.deviceType.name
        except (AttributeError, TypeError, RuntimeError):
            pass
        self._observed_renderers.add((self.backend, self.device, device_type))
        popup = getattr(getattr(self.controller, "_preview_window", None), "_rhi_popup", None)
        self._shadow_paints_at_first = getattr(
            getattr(popup, "_shadow_frame", None), "_paint_count", None
        )
        self._shadow_generations_at_first = getattr(
            getattr(popup, "_shadow_cache", None), "generations", None
        )
        event("gpu_presented", self.generation, backend=self.backend)
        if hasattr(self, "_before_hover"):
            event("video_cost", self.generation, **counter_delta(self._before_hover))
        QTimer.singleShot(self.hold_ms, self._release)

    def _frame(self, area, serial):
        if (
            self.active is None
            or self._intermediate
            or not self._input_started
            or not serial
            or self.last_serial == serial
        ):
            return
        self.last_serial = serial
        self._presented_frames += 1
        event("frame_presented", self.generation, serial=serial)

    def _preview_still_active(self):
        if not self.grid._long_press_active:
            return False
        if hasattr(self.controller, "_active"):
            return self.controller._active
        # Older controllers track visibility only on the active native tool.
        window = self.controller._preview_window
        host = window._rhi_popup if getattr(window, "_using_rhi_popup", False) else window
        return host is not None and host.isVisible()

    def _release(self):
        if self.active is None or self._releasing:
            return
        self._releasing = True
        if self.presented and not self._preview_still_active():
            self.failures += 1
            event("ended_before_release", self.generation)
        if self.presented and self.plan.get("capture_frames"):
            window = getattr(self.controller, "_preview_window", None)
            popup = getattr(window, "_rhi_popup", None)
            image = None
            if popup is not None and getattr(window, "_using_rhi_popup", False):
                image = popup._video_area._surface_stack.currentWidget().grabFramebuffer()
            elif getattr(window, "_frame", None) is not None:
                image = window._frame.grab().toImage()
            if image is not None and not image.isNull():
                image.save(str(self.metadata_path.parent / f"frame-{self.generation:04d}.png"))
        if not self.presented:
            event("cancellation", self.generation)
        released_ms = time.perf_counter() * 1000
        event("release", self.generation)
        self._mouse(QEvent.Type.MouseButtonRelease, Qt.MouseButton.NoButton)
        self._finish_desktop(released_ms)
        QTimer.singleShot(200, self._after_close)

    def _finish_desktop(self, released_ms: float):
        probe, self._desktop = self._desktop, None
        if probe is None:
            return
        try:
            if not probe.ready.is_set():
                event("desktop_validation", self.generation, status="helper_no_frames", exit_code=probe.process.poll())
                return
            if self._reveal_ms is None or self._press_ms is None or self._desktop_rect is None:
                event("desktop_validation", self.generation, status="no_gpu_reveal")
                return
            config = self.active["desktop_probe"]
            left, y, width = config["region"]
            window_left, top, right, bottom = self._desktop_rect
            if not (window_left <= left and left + width <= right and top <= y < bottom):
                event("desktop_validation", self.generation, status="region_outside_preview")
                return
            frames = probe.between(self._press_ms, released_ms)
            if "video_rgb" not in config:
                around_reveal = [(round(stamp - self._reveal_ms, 3), accumulated, rgb)
                                 for stamp, accumulated, rgb in frames if abs(stamp - self._reveal_ms) < 120]
                event("desktop_calibration", self.generation, samples=around_reveal)
                return
            status, stamp = match_desktop_video(frames, config["video_rgb"], reveal_ms=self._reveal_ms)
            event("desktop_validation", self.generation, status=status)
            if stamp is not None:
                event("desktop_video_visible", self.generation, present_ms=stamp, clock="dxgi_last_present")
        finally:
            probe.close()

    def _after_close(self):
        if self._finishing or self.active is None:
            return
        window = getattr(self.controller, "_preview_window", None)
        playback = getattr(window, "_threaded_playback", None)
        preload = getattr(self.runtime, "_video_preload", None)
        if (playback is not None and playback.busy) or (preload is not None and preload.busy):
            # The close delay can end before the decoder acknowledges source
            # retirement. Keep the watchdog and the current sample active.
            QTimer.singleShot(20, self._after_close)
            return
        self.timeout.stop()
        objects = {}
        for root in self.app.topLevelWidgets():
            for obj in [root, *root.findChildren(QObject)]:
                objects[id(obj)] = obj
        players = sum(obj.metaObject().className() == "QMediaPlayer" for obj in objects.values())
        areas = [obj for obj in objects.values() if obj.metaObject().className() == "VideoArea"]
        retained = sum(
            getattr(obj, "_last_presented_video_frame", None) is not None for obj in areas
        )
        sources = sum(getattr(obj, "_current_source", None) is not None for obj in areas)
        sink_frames = 0
        texture_bytes = 0
        for area in areas:
            sink = getattr(area, "_video_sink", None)
            if sink is not None and sink.videoFrame().isValid():
                sink_frames += 1
            native = getattr(area, "_renderer", None)
            edited = getattr(getattr(area, "_edit_viewer", None), "_renderer", None)
            for renderer in (native, edited):
                gl_textures = getattr(renderer, "_tex_mgr", None)
                if gl_textures is not None and gl_textures.has_texture():
                    width, height = gl_textures.texture_size()
                    if width > 1 or height > 1:
                        if gl_textures.has_video_texture():
                            ten_bit = gl_textures.video_metadata()[0] == 2
                            texture_bytes += (width * height + (width // 2) * (height // 2) * 2) * (2 if ten_bit else 1)
                        else:
                            texture_bytes += width * height * 4
                for name in ("_tex_rgba", "_tex_y", "_tex_uv"):
                    texture = getattr(renderer, name, None)
                    if texture is not None:
                        size = texture.pixelSize()
                        if size.width() <= 1 and size.height() <= 1:
                            continue
                        bpp = {"R8": 1, "RG8": 2, "R16": 2, "RG16": 4, "RGBA8": 4}.get(
                            texture.format().name, 4
                        )
                        texture_bytes += size.width() * size.height() * bpp
        from iPhoto.utils import ffmpeg

        cache = ffmpeg._probe_video_rotation_info_cached.cache_info()
        popup = getattr(window, "_rhi_popup", None)
        shadow_now = getattr(getattr(popup, "_shadow_frame", None), "_paint_count", None)
        shadow_before = getattr(self, "_shadow_paints_at_first", None)
        shadow_generations = getattr(getattr(popup, "_shadow_cache", None), "generations", None)
        shadow_generation_before = getattr(self, "_shadow_generations_at_first", None)

        event(
            "closed",
            self.generation,
            players=players,
            video_areas=len(areas),
            retained_frames=retained,
            media_sources=sources,
            sink_frames=sink_frames,
            threaded_decoder_busy=bool(playback is not None and playback.busy),
            media_texture_bytes=texture_bytes,
            foreground_lease_held=getattr(self.controller, "_lease", None) is not None,
            probe_cache_hits=cache.hits,
            probe_cache_misses=cache.misses,
            shadow_paints_during_playback=(
                shadow_now - shadow_before
                if shadow_now is not None and shadow_before is not None
                else None
            ),
            shadow_generations_during_playback=(
                shadow_generations - shadow_generation_before
                if shadow_generations is not None and shadow_generation_before is not None
                else None
            ),
            decoded_frames=self._decoded_frames,
            presented_frames=self._presented_frames,
            coalesced_or_unpresented=max(0, self._decoded_frames - self._presented_frames),
        )
        if self.active.get("scenario") != "cancel" and not self.presented and not self._input_cancelled:
            self.failures += 1
        delay_ms = max(0, int(self.active.get("gap_after_ms", 50)))
        self.completed += 1
        self.active = None
        QTimer.singleShot(delay_ms, self._next)

    def _heartbeat_tick(self):
        now = time.perf_counter()
        if self.active is not None:
            event(
                "gui_delay",
                self.generation,
                duration_ms=max(0.0, (now - self._expected_tick) * 1000),
            )
        self._expected_tick = now + 0.016

    def _awake(self):
        self.gui_task_started = time.perf_counter()

    def _blocked(self):
        if self.active is not None and self.gui_task_started is not None:
            event(
                "gui_task",
                self.generation,
                duration_ms=(time.perf_counter() - self.gui_task_started) * 1000,
            )
        self.gui_task_started = None

    def _start_resources(self):
        try:
            import psutil
        except ImportError:
            sample = _windows_process_sampler() if sys.platform == "win32" else None
        else:
            process = psutil.Process()
            process.cpu_percent(None)

            def sample():
                try:
                    return dict(
                        rss_bytes=process.memory_info().rss,
                        private_bytes=getattr(process.memory_info(), "private", None),
                        cpu_percent=process.cpu_percent(None),
                        threads=process.num_threads(),
                        handles=process.num_handles() if hasattr(process, "num_handles") else process.num_fds(),
                    )
                except (psutil.Error, OSError):
                    return {}
        self.resource_support = sample is not None
        if sample is None:
            return

        def collect():
            try:
                gpu = _windows_gpu_counters() if sys.platform == "win32" else None
            except OSError:
                gpu = None
            next_gpu_sample = 0.0
            try:
                while not self._stop.wait(0.25):
                    generation = self.generation
                    stage = "resource_idle" if self.active is None else "resource"
                    values = sample()
                    if gpu is not None and time.monotonic() >= next_gpu_sample:
                        gpu_values = gpu[0]()
                        if gpu_values:
                            values.update(gpu_values)
                            self.gpu_resource_support = True
                        next_gpu_sample = time.monotonic() + 1.0
                    event(stage, generation, **values)
            finally:
                if gpu is not None:
                    gpu[1]()

        self.resource_thread = threading.Thread(
            target=collect, name="preview-benchmark-resources", daemon=True
        )
        self.resource_thread.start()

    def _finish(self, result, code):
        if self._finishing:
            return
        self._finishing = True
        self._stop.set()
        self._heartbeat.stop()
        self.timeout.stop()
        if self._desktop is not None:
            self._desktop.close()
            self._desktop = None
        self.controller.close_preview(False)
        for restore in reversed(self.restores):
            restore()
        self.restores.clear()
        qt_platform = self.app.platformName()
        native = _native_gpu_preview_run(qt_platform, sys.platform, self._observed_renderers)
        packaged = "__compiled__" in globals() or bool(getattr(sys, "frozen", False))
        payload = dict(
            schema=1,
            result=result,
            completed=self.completed,
            failed=self.failures,
            commit=os.environ.get("IPHOTO_PREVIEW_BENCHMARK_COMMIT", "unknown"),
            platform=sys.platform,
            pid=os.getpid(),
            machine=platform.machine(),
            os_version=platform.version(),
            python=platform.python_version(),
            qt=qVersion(),
            screens=[{
                "size": [screen.geometry().width(), screen.geometry().height()],
                "dpr": screen.devicePixelRatio(),
                "refresh_hz": screen.refreshRate(),
            } for screen in self.app.screens()],
            graphics_backend=self.backend,
            graphics_device=self.device,
            observed_backends=sorted({backend for backend, _, _ in self._observed_renderers}),
            qt_platform=qt_platform,
            native=native,
            packaged=packaged,
            performance_evidence=(
                result == "complete" and native and packaged and not self.plan.get("capture_frames", False)
                and not self.plan.get("desktop_timestamp_exe")
            ),
            qt_program_cache_test_mode=QStandardPaths.isTestModeEnabled(),
            qt_program_cache_root=QStandardPaths.writableLocation(QStandardPaths.StandardLocation.GenericCacheLocation),
            shader_cache_namespace=os.environ.get("IPHOTO_PREVIEW_SHADER_CACHE_NAMESPACE"),
            threaded_preview=os.environ.get("IPHOTO_WINDOWS_THREADED_PREVIEW") == "1",
            variant=os.environ.get("IPHOTO_PREVIEW_BENCHMARK_VARIANT", "final"),
            experiments=os.environ.get("IPHOTO_PREVIEW_EXPERIMENTS", "").split(",")
            if os.environ.get("IPHOTO_PREVIEW_EXPERIMENTS") else [],
            frame_captures=bool(self.plan.get("capture_frames", False)),
            desktop_timestamp=bool(self.plan.get("desktop_timestamp_exe")),
            resource_metrics=getattr(self, "resource_support", False),
            gpu_utilization="windows_performance_counters" if getattr(self, "gpu_resource_support", False)
            else "not_collected",
            samples=getattr(self, "samples", []),
        )
        self.metadata_path.parent.mkdir(parents=True, exist_ok=True)
        self.metadata_path.write_text(json.dumps(payload, indent=2) + "\n")
        QTimer.singleShot(0, lambda: self.app.exit(code))

    def _unexpected_quit(self):
        if self._finishing:
            return
        self._stop.set()
        self.metadata_path.parent.mkdir(parents=True, exist_ok=True)
        self.metadata_path.write_text(
            json.dumps(
                dict(
                    schema=1,
                    result="interrupted",
                    completed=self.completed,
                    failed=self.failures,
                    native=False,
                    packaged=False,
                    performance_evidence=False,
                ),
                indent=2,
            )
            + "\n"
        )


def maybe_start_preview_benchmark(app, runtime):
    value = os.environ.get("IPHOTO_PREVIEW_BENCHMARK_PLAN", "").strip()
    if not value:
        return None
    harness = PreviewBenchmarkHarness(
        app,
        runtime,
        Path(value),
        Path(os.environ.get("IPHOTO_PREVIEW_BENCHMARK_METADATA", "preview-runtime.json")),
    )
    QTimer.singleShot(0, harness.start)
    return harness
