#!/usr/bin/env python3
"""Check real Windows preview handoffs and alpha corners with synthetic media.

Desktop captures do not force a QRhi draw. This is source-level functional
evidence; use the Gallery benchmark separately for gestures and performance.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import subprocess
import sys
import time
from itertools import product
from pathlib import Path
from threading import Thread

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tools.windows_fullscreen_probe import capture_visible_regions


_MIN_INTERMEDIATE_FRAMES = 2


def dominant_channel(rgb):
    values = tuple(rgb[:3])
    index = max(range(3), key=values.__getitem__)
    return index if values[index] - max(values[i] for i in range(3) if i != index) > 70 else None


def composite_pixel(background, foreground):
    alpha = foreground[3] / 255.0
    return tuple(round(background[i] * (1.0 - alpha) + foreground[i] * alpha) for i in range(3))


def pixel_error(actual, expected):
    return max(abs(actual[i] - expected[i]) for i in range(3))


def process_metrics():
    import ctypes
    from ctypes import wintypes

    class MemoryCounters(ctypes.Structure):
        _fields_ = [("cb", wintypes.DWORD), ("PageFaultCount", wintypes.DWORD)] + [
            (name, ctypes.c_size_t)
            for name in (
                "PeakWorkingSetSize",
                "WorkingSetSize",
                "QuotaPeakPagedPoolUsage",
                "QuotaPagedPoolUsage",
                "QuotaPeakNonPagedPoolUsage",
                "QuotaNonPagedPoolUsage",
                "PagefileUsage",
                "PeakPagefileUsage",
            )
        ]

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.GetCurrentProcess.argtypes = []
    kernel.GetCurrentProcess.restype = wintypes.HANDLE
    kernel.GetProcessHandleCount.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    kernel.GetProcessHandleCount.restype = wintypes.BOOL
    psapi = ctypes.WinDLL("psapi", use_last_error=True)
    psapi.GetProcessMemoryInfo.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(MemoryCounters),
        wintypes.DWORD,
    ]
    psapi.GetProcessMemoryInfo.restype = wintypes.BOOL
    handle = kernel.GetCurrentProcess()
    counters = MemoryCounters(cb=ctypes.sizeof(MemoryCounters))
    handles = wintypes.DWORD()
    result = {}
    if psapi.GetProcessMemoryInfo(handle, ctypes.byref(counters), counters.cb):
        result["rss_bytes"] = counters.WorkingSetSize
    if kernel.GetProcessHandleCount(handle, ctypes.byref(handles)):
        result["handles"] = handles.value
    return result


def native_window_origin(hwnd):
    import ctypes
    from ctypes import wintypes

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
    user32.GetWindowRect.restype = wintypes.BOOL
    rect = wintypes.RECT()
    if user32.GetWindowRect(hwnd, ctypes.byref(rect)):
        return rect
    raise ctypes.WinError(ctypes.get_last_error())


def window_under_popup(hwnd):
    import ctypes
    from ctypes import wintypes

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.WindowFromPoint.argtypes = [wintypes.POINT]
    user32.WindowFromPoint.restype = wintypes.HWND
    rect = native_window_origin(hwnd)
    center = wintypes.POINT((rect.left + rect.right) // 2, (rect.top + rect.bottom) // 2)
    return user32.WindowFromPoint(center)


class DesktopRevealProbe:
    """Timestamp a composited desktop pixel without waiting on the Qt event loop."""

    def __init__(self, rect, log_path: Path, timestamp_exe: Path | None):
        self.target = self.match = None
        self.animation = self.first_video = None
        self.started = False
        self.clock = "dxgi_last_present" if timestamp_exe else "ffmpeg_receipt"
        size = 8
        self._frame_bytes = size * size * 4
        y = (rect.top + rect.bottom) // 2
        if timestamp_exe:
            command = [str(timestamp_exe), str(rect.left), str(y), str(rect.right - rect.left)]
            self._frames = self._dxgi_frames
        else:
            x = (rect.left + rect.right) // 2
            command = [
                "ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-filter_complex",
                f"ddagrab=video_size={size}x{size}:offset_x={x}:offset_y={y}:framerate=120:draw_mouse=0:dup_frames=0,"
                "hwdownload,format=bgra", "-c:v", "rawvideo", "-threads", "1", "-fps_mode", "passthrough",
                "-flush_packets", "1", "-f", "rawvideo", "pipe:1",
            ]
            self._frames = self._ffmpeg_frames
        with log_path.open("wb") as diagnostics:
            self._process = subprocess.Popen(
                command,
                stdout=subprocess.PIPE, stderr=diagnostics, creationflags=subprocess.CREATE_NO_WINDOW,
            )
        self._thread = Thread(target=self._sample, daemon=True)
        self._thread.start()

    def close(self):
        if self._process.poll() is None:
            self._process.kill()
        self._process.wait(timeout=3)
        self._thread.join(timeout=1)
        self._process.stdout.close()

    def _sample(self):
        for stamp, rgb, spans in self._frames():
            self.started = True
            observed_channel = dominant_channel(rgb)
            animation = self.animation
            if animation is not None and spans:
                generation, channel, started_at, origin, dpr, frames = animation
                if stamp >= started_at:
                    left, right = spans[2 * channel:2 * channel + 2]
                    if left >= 0:
                        bounds = [round(origin + left / dpr), round(origin + right / dpr)]
                        if not frames or frames[-1]["bounds"] != bounds:
                            frames.append(dict(ms=round((stamp - started_at) * 1000, 1), bounds=bounds))
                    if observed_channel is not None and (self.first_video is None or self.first_video[0] != generation):
                        self.first_video = generation, stamp
            target = self.target
            if target is not None:
                generation, channel, armed_at = target
                if (stamp >= armed_at and (self.match is None or self.match[0] != generation)
                        and observed_channel == channel):
                    self.match = generation, stamp

    def _dxgi_frames(self):
        for row in self._process.stdout:
            stamp, red, green, blue, *spans = row.split()
            yield float(stamp), (int(red), int(green), int(blue)), tuple(map(int, spans))

    def _ffmpeg_frames(self):
        while True:
            pixels = self._process.stdout.read(self._frame_bytes)
            if len(pixels) != self._frame_bytes:
                return
            yield time.perf_counter(), (pixels[2], pixels[1], pixels[0]), ()


def run(output: Path, repetitions: int, hold_ms: int, check_animation: bool = False,
        compatible_pairs: bool = False, desktop_timestamp_exe: Path | None = None,
        *, alternate_layouts: bool = False) -> int:
    if sys.platform != "win32":
        raise RuntimeError("This probe requires a visible Windows desktop")
    output.mkdir(parents=True, exist_ok=False)
    from iPhoto.utils.ffmpeg import _run_command

    colors = ("red", "lime", "blue")
    dimensions = ((320, 240), (240, 320), (320, 180))
    media = {}
    for profile, shift in product(range(len(dimensions)), range(2 if compatible_pairs and not alternate_layouts else 1)):
        width, height = dimensions[profile]
        channel = (profile + shift) % len(colors)
        color = colors[channel]
        source = output / (f"{color}-{width}x{height}.mp4" if compatible_pairs else f"{color}.mp4")
        media[profile, shift] = (channel, width, height, source)
        result = _run_command(
            [
                "ffmpeg",
                "-hide_banner",
                "-loglevel",
                "error",
                "-f",
                "lavfi",
                "-i",
                f"color=c={color}:size={width}x{height}:rate=30",
                "-t",
                "2",
                "-an",
                "-c:v",
                "libx264",
                "-preset",
                "ultrafast",
                "-pix_fmt",
                "yuv420p",
                "-color_trc",
                "bt709",
                str(source),
            ],
            timeout_seconds=30,
        )
        if result.returncode:
            raise RuntimeError(result.stderr.decode(errors="replace"))

    from iPhoto.gui.main import _configure_qt_opengl_defaults

    _configure_qt_opengl_defaults()
    from PySide6.QtCore import QPoint, QRect, QSize, Qt, QTimer, qVersion
    from PySide6.QtGui import QColor, QPainter, QPixmap
    from PySide6.QtWidgets import QApplication, QWidget

    from iPhoto.application.services.video_preparation_service import PreparedVideo
    from iPhoto.domain.video_metadata import VideoMetadata
    from iPhoto.gui.detail_pipeline import AssetSourceIdentity, DetailRenderTransaction
    from iPhoto.gui.ui.widgets.preview_window import PreviewWindow

    class Host(QWidget):
        color = QColor("#f5f0d0")

        def paintEvent(self, _event):
            painter = QPainter(self)
            painter.fillRect(self.rect(), self.color)

    class ObservedPreview(PreviewWindow):
        def _finish_animation(self, generation, epoch):
            if self._animation_is_current(generation, epoch):
                state["animation_ended_at"] = time.perf_counter()
                if reveal_probe is not None:
                    reveal_probe.target = (generation, state["channel"], state["animation_ended_at"])
            super()._finish_animation(generation, epoch)

        def _gpu_presented(self, generation):
            parked = self._parked_preview is not None
            presented = self._presented
            if parked and not self._animation_complete and self._gpu_request_is_current(self._rhi_popup, generation):
                state["warm_ready_during_animation"] = True
            state["revealing_parked_popup"] = parked and not presented
            super()._gpu_presented(generation)

        def _show_feedback_host(self):
            opening = self._feedback_host is self and not self.isVisible()
            super()._show_feedback_host()
            if opening and not check_animation:
                capture_opening()

    app = QApplication([])
    if app.platformName() != "windows":
        raise RuntimeError("Offscreen/minimal platforms cannot validate desktop composition")
    host = Host(
        None,
        Qt.WindowType.Tool
        | Qt.WindowType.FramelessWindowHint
        | Qt.WindowType.WindowStaysOnTopHint
        | Qt.WindowType.WindowDoesNotAcceptFocus,
    )
    host.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
    available = app.primaryScreen().availableGeometry()
    host_size = QSize(min(1000, available.width() - 40), min(800, available.height() - 40))
    host.setGeometry(
        QRect(
            available.center() - QPoint(host_size.width() // 2, host_size.height() // 2), host_size
        )
    )
    host.show()
    window = ObservedPreview(host)
    reveal_probe = None
    if compatible_pairs:
        rect = native_window_origin(int(host.winId()))
        reveal_probe = DesktopRevealProbe(
            rect, output / "desktop-capture.log", desktop_timestamp_exe,
        )
    samples, errors, snapshots = [], [], []
    state = {"generation": 0, "revealed": False, "finished": False}
    backgrounds = ("#f5f0d0", "#262b38", "#bfa36b")
    thumbnails = ((255, 0, 255), (0, 255, 255), (255, 255, 0))
    expect_warm = compatible_pairs and window._park_timer is not None

    def fail(reason, **details):
        errors.append(dict(generation=state["generation"], reason=reason, **details))

    def capture_opening():
        generation = state["generation"]
        if generation < 2 or state["opening_checked"]:
            return
        state["opening_checked"] = True

        # Give the compositor time to display a retained window image while
        # the GUI thread is still inside show and has not serviced its repaint.
        time.sleep(0.05)
        rect = host.geometry()
        record, image = capture_visible_regions(rect, [host.screen()])[0]
        if (
            image is None or record["status"] != "captured"
            or record["capture_rect_global"] != list(rect.getRect())
        ):
            fail("incomplete_opening_capture", capture=record)
            return

        previous = state["previous_channel"]
        stride = max(1, round(12 * record["dpr"]))
        for y in range(stride, image.height(), stride):
            for x in range(stride, image.width(), stride):
                rgb = image.pixelColor(x, y).getRgb()[:3]
                if (
                    pixel_error(rgb, thumbnails[previous]) <= 8
                    or dominant_channel(rgb) == previous
                ):
                    fail("previous_preview_visible_at_open", observed=rgb)
                    image.save(str(output / f"opening-{generation:03d}.png"))
                    return

    def snapshot():
        popup = window._rhi_popup
        area = popup._video_area
        texture_bytes = 0
        for renderer in (area.renderer, area.edit_viewer._renderer):
            for name in ("_tex_rgba", "_tex_y", "_tex_uv"):
                texture = getattr(renderer, name, None)
                if texture is not None:
                    size = texture.pixelSize()
                    if size.width() > 1 or size.height() > 1:
                        texture_bytes += size.width() * size.height() * 4
        widgets = {
            id(obj): obj
            for root in app.topLevelWidgets()
            for obj in [root, *root.findChildren(QWidget)]
        }
        record = dict(
            generation=state["generation"],
            widgets=len(widgets),
            source_active=area.current_source() is not None,
            retained_frame=area._last_presented_video_frame is not None,
            sink_frame=area._video_sink.videoFrame().isValid(),
            media_texture_bytes=texture_bytes,
            shadow_generations=popup._shadow_cache.generations,
        )
        record.update(process_metrics())
        snapshots.append(record)
        if any(
            record[key]
            for key in ("source_active", "retained_frame", "sink_frame", "media_texture_bytes")
        ):
            fail("media_retained_after_close", snapshot=record)

    def capture_animation():
        # A scanline across the anchor measures the thumbnail users see, even
        # if Qt coalesces several geometry changes into a single desktop frame.
        row = QRect(host.x(), state["anchor"].center().y(), host.width(), 1)
        record, image = capture_visible_regions(row, [host.screen()])[0]
        if record["status"] != "captured":
            if not state["animation_capture_failed"]:
                fail("incomplete_animation_capture", capture=record)
            state["animation_capture_failed"] = True
            return
        color = thumbnails[state["channel"]]
        y = image.height() // 2
        center = round((state["anchor"].center().x() - row.x()) * record["dpr"])
        if (compatible_pairs and not state["early_pixel_failed"]
                and dominant_channel(image.pixelColor(center, y).getRgb()) is not None):
            fail("visible_media_before_reveal")
            state["early_pixel_failed"] = True
        pixels = [x for x in range(0, image.width(), 4)
                  if pixel_error(image.pixelColor(x, y).getRgb(), color) <= 8]
        if pixels:
            dpr = record["dpr"]
            bounds = [round(row.x() + pixels[0] / dpr), round(row.x() + (pixels[-1] + 4) / dpr)]
            frames = state["animation_frames"]
            if not frames or bounds != frames[-1]["bounds"]:
                frames.append({
                    "ms": round((time.perf_counter() - state["activated_at"]) * 1000, 1),
                    "bounds": bounds,
                })

    def capture():
        if check_animation and not state["revealed"]:
            if desktop_timestamp_exe is None:
                capture_animation()
            return
        popup = window._rhi_popup
        if popup is None or not popup.isVisible() or state["finished"]:
            return
        content = popup._content_frame
        rect = QRect(content.mapToGlobal(QPoint()), content.size())
        captures = capture_visible_regions(rect, [popup.screen()])
        record, image = captures[0]
        if (
            image is None
            or record["status"] != "captured"
            or record["capture_rect_global"] != list(rect.getRect())
        ):
            fail("incomplete_capture", capture=record)
            return
        center = image.pixelColor(image.width() // 2, image.height() // 2).getRgb()[:3]
        channel = dominant_channel(center)
        opacity = popup.windowOpacity()
        if opacity == 0.0:
            expected = (
                thumbnails[state["channel"]] if window._feedback_painted else host.color.getRgb()[:3]
            )
            if pixel_error(center, expected) > 8:
                fail("visible_media_before_reveal", observed=center)
        elif channel is not None and channel != state["channel"]:
            fail("stale_media_visible", observed=center)
        elif channel == state["channel"]:
            state["matching_captures"] += 1
            if state["matching_captures"] == 1 and state["generation"] <= 3:
                image.save(str(output / f"sample-{state['profile']}.png"))

        shadow = popup._shadow_cache.pixmap
        if opacity == 1.0 and shadow is not None:
            shadow_image = shadow.toImage()
            shadow_dpr = shadow.devicePixelRatio()
            dpr = record["dpr"]
            for x, y in (
                (1, 1),
                (image.width() - 2, 1),
                (1, image.height() - 2),
                (image.width() - 2, image.height() - 2),
            ):
                sx = round((content.x() + x / dpr) * shadow_dpr)
                sy = round((content.y() + y / dpr) * shadow_dpr)
                expected = composite_pixel(
                    host.color.getRgb()[:3], shadow_image.pixelColor(sx, sy).getRgb()
                )
                observed = image.pixelColor(x, y).getRgb()[:3]
                if pixel_error(observed, expected) > 8:
                    fail("opaque_corner", corner=[x, y], observed=observed, expected=expected)
        if len(errors) > state["errors_at_start"] and not state["failure_saved"]:
            image.save(str(output / f"failure-{state['generation']:03d}.png"))
            state["failure_saved"] = True

    capture_timer = QTimer()
    capture_timer.setTimerType(Qt.TimerType.PreciseTimer)
    capture_timer.setInterval(16)
    capture_timer.timeout.connect(capture)
    deadline = QTimer()
    deadline.setSingleShot(True)

    def finish():
        if state["finished"]:
            return
        capture_timer.stop()
        deadline.stop()
        state["finished"] = True
        summary = dict(
            passed=not errors and len(samples) == repetitions,
            performance_evidence=False,
            platform=app.platformName(),
            qt=qVersion(),
            dpr=host.devicePixelRatioF(),
            refresh_hz=host.screen().refreshRate(),
            requested_samples=repetitions,
            samples=samples,
            errors=errors,
            closed_snapshots=snapshots,
        )
        if compatible_pairs:
            warm_times = sorted(
                s["animation_to_desktop_capture_ms"] for s in samples
                if s.get("warm_popup_reused") and "animation_to_desktop_capture_ms" in s
            )
            summary["warm_handoff"] = dict(
                clock=reveal_probe.clock,
                samples=len(warm_times),
                ready_during_animation=sum(s.get("warm_ready_during_animation", False) for s in samples),
                desktop_p95_ms=warm_times[math.ceil(0.95 * len(warm_times)) - 1] if warm_times else None,
                target_ms=2000 / host.screen().refreshRate(),
                expired=state.get("parked_popup_expired"),
            )
            summary["alternate_layouts"] = alternate_layouts
        (output / "result.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
        print(
            json.dumps(
                {
                    key: value
                    for key, value in summary.items()
                    if key not in {"samples", "closed_snapshots", "errors"}
                }
                | {"errors": errors[:5], "error_count": len(errors)}
            ),
            flush=True,
        )
        window.close()
        host.close()
        app.exit(0 if summary["passed"] else 1)

    def close_sample():
        capture()
        deadline.stop()
        capture_timer.stop()
        if state["matching_captures"] == 0:
            fail("no_current_media_capture")
        if window._rhi_popup._shadow_cache.generations != state["shadow_generations"]:
            fail("shadow_regenerated_during_playback")
        sample = dict(
            generation=state["generation"],
            profile=state["profile"],
            background=host.color.name(),
            reveal_ms=state["reveal_ms"],
            matching_captures=state["matching_captures"],
            opening_checked=state["opening_checked"],
        )
        ended = state["animation_ended_at"]
        if compatible_pairs and ended is not None:
            sample["animation_to_reveal_ms"] = (state["revealed_at"] - ended) * 1000
            match = reveal_probe.match
            if match is not None and match[0] == state["generation"]:
                sample["animation_to_desktop_capture_ms"] = (match[1] - ended) * 1000
            else:
                fail("missing_reveal_pixel")
            first_video = reveal_probe.first_video
            if first_video is not None and first_video[0] == state["generation"] and first_video[1] < ended:
                fail("visible_media_before_animation_end")
            reveal_probe.animation = None
            sample["warm_ready_during_animation"] = state["warm_ready_during_animation"]
            sample["warm_popup_reused"] = state["warm_popup_reused"]
        if check_animation:
            final_width = window._rhi_popup._content_size.width()
            anchor_width = state["anchor"].width()
            frames = state["animation_frames"]
            intermediate = {
                right - left for left, right in (frame["bounds"] for frame in frames)
                if anchor_width + 8 < right - left < final_width - 8
            }
            sample["animation"] = dict(
                anchor_width=anchor_width, final_width=final_width,
                intermediate_frames=len(intermediate), frames=frames,
            )
            if len(intermediate) < _MIN_INTERMEDIATE_FRAMES:
                fail("missing_intermediate_animation_frames", count=len(intermediate))
        state["closing_sample"] = sample
        window.close_preview(delayed=compatible_pairs)

    def closed(generation):
        sample = state.pop("closing_sample", None)
        if sample is None or sample["generation"] != generation:
            return
        if expect_warm and window._parked_preview is not None:
            popup = window._rhi_popup
            sample["input_passed_through"] = window_under_popup(int(popup.winId())) == int(host.winId())
            if not sample["input_passed_through"]:
                fail("parked_popup_intercepts_input")
        if expect_warm and window._parked_preview is None:
            fail("popup_not_parked")
        snapshot()
        samples.append(sample)
        if len(samples) % 10 == 0:
            print(f"completed={len(samples)} errors={len(errors)}", flush=True)
        QTimer.singleShot(100, next_sample)

    def revealed(generation):
        if generation != state["generation"] or state["revealed"]:
            fail("duplicate_or_stale_reveal", event_generation=generation)
            return
        state["revealed"] = True
        state["warm_popup_reused"] = state.get("revealing_parked_popup", False)
        state["revealed_at"] = time.perf_counter()
        state["reveal_ms"] = (state["revealed_at"] - state["started"]) * 1000
        state["shadow_generations"] = window._rhi_popup._shadow_cache.generations
        QTimer.singleShot(hold_ms, close_sample)

    window.mediaPresented.connect(revealed)
    window.previewClosed.connect(closed)
    window.playbackUnavailable.connect(lambda _g: (fail("playback_unavailable"), finish()))
    deadline.timeout.connect(lambda: (fail("request_timeout"), finish()))

    def start_sample():
        generation = state["generation"]
        index, shift = divmod(generation - 1, 2) if compatible_pairs and not alternate_layouts else (generation - 1, 0)
        index %= 3
        channel, width, height, source = media[index, shift]
        adjustments = {"Exposure": 0.2} if index == 1 and not alternate_layouts else {}
        profile = "raw" if alternate_layouts else ("raw", "edited", "live_motion")[index]
        prepared = PreparedVideo(
            str(index),
            source,
            source,
            source.stat().st_size,
            source.stat().st_mtime_ns,
            VideoMetadata(0, width, height, False, 2, "bt709"),
            adjustments,
            None,
            bool(adjustments),
            bool(adjustments),
        )
        transaction = DetailRenderTransaction(
            generation,
            str(index),
            "live_motion" if profile == "live_motion" else "video",
            AssetSourceIdentity.create(source),
            workflow="long_press_preview",
        )
        state.update(
            previous_channel=state.get("channel"),
            channel=channel,
            profile=profile,
            started=time.perf_counter(),
            revealed=False,
            matching_captures=0,
            errors_at_start=len(errors),
            failure_saved=False,
            opening_checked=False,
            animation_frames=[],
            animation_capture_failed=False,
            animation_ended_at=None,
            warm_ready_during_animation=False,
            revealing_parked_popup=False,
            early_pixel_failed=False,
        )
        placeholder = QPixmap(320, 240)
        placeholder.fill(QColor(*thumbnails[channel]))
        center = host.mapToGlobal(host.rect().center() + QPoint(80 * (index - 1), 0))
        state["anchor"] = QRect(center.x() - 40, center.y() - 40, 80, 80)
        window.show_placeholder(
            placeholder,
            state["anchor"],
            request_generation=generation,
            defer_show=True,
        )
        window.prepare_preview(prepared, transaction)
        popup = window._rhi_popup
        for surface in (popup._video_area.renderer, popup._video_area.edit_viewer):
            if not surface.testAttribute(Qt.WidgetAttribute.WA_AlwaysStackOnTop):
                fail("transparent_surface_stacking_changed")
        deadline.start(10000)

        def activate():
            state["activated_at"] = time.perf_counter()
            if check_animation and desktop_timestamp_exe is not None:
                reveal_probe.animation = (
                    generation, channel, state["activated_at"], host.x(),
                    host.devicePixelRatioF(), state["animation_frames"],
                )
            window.activate_preview(generation)
            capture_timer.start()

        if compatible_pairs:
            from iPhoto.config import LONG_PRESS_THRESHOLD_MS

            QTimer.singleShot(LONG_PRESS_THRESHOLD_MS, activate)
        else:
            activate()

    def next_sample():
        if len(samples) >= repetitions:
            if expect_warm:
                QTimer.singleShot(2050, check_expiry)
            else:
                finish()
            return
        state["generation"] += 1
        background_index = state["generation"] - 1 + (state["generation"] - 1) // 3
        host.color = QColor(backgrounds[background_index % len(backgrounds)])
        host.update()
        QTimer.singleShot(80, start_sample)

    def check_expiry():
        expired = window._parked_preview is None and window._rhi_popup.isHidden()
        state["parked_popup_expired"] = expired
        if not expired:
            fail("parked_popup_did_not_expire")
        finish()

    def start_when_capture_ready():
        if reveal_probe is None or reveal_probe.started:
            deadline.stop()
            next_sample()
        else:
            QTimer.singleShot(40, start_when_capture_ready)

    if reveal_probe is not None:
        deadline.start(5000)
    QTimer.singleShot(150, start_when_capture_ready)
    try:
        return app.exec()
    finally:
        if reveal_probe is not None:
            reveal_probe.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--repetitions", type=int, default=30)
    parser.add_argument("--hold-ms", type=int, default=200)
    parser.add_argument("--check-animation", action="store_true",
                        help="sample desktop pixels during the opening animation")
    parser.add_argument("--compatible-pairs", action="store_true",
                        help="repeat each layout/profile with different content and measure handoff")
    parser.add_argument("--alternate-layouts", action="store_true",
                        help="alternate aspect ratios while retaining one raw rendering profile")
    parser.add_argument("--desktop-timestamp-exe", type=Path,
                        help="use the compiled DXGI timestamp helper for compatible-pair timing")
    arguments = parser.parse_args()
    if arguments.repetitions < 1 or arguments.hold_ms < 100:
        parser.error("repetitions must be positive and hold-ms must be at least 100")
    timestamp_exe = arguments.desktop_timestamp_exe
    if timestamp_exe is not None and (not arguments.compatible_pairs or not timestamp_exe.is_file()):
        parser.error("--desktop-timestamp-exe requires an existing helper and --compatible-pairs")
    if arguments.alternate_layouts and not arguments.compatible_pairs:
        parser.error("--alternate-layouts requires --compatible-pairs")
    os.environ.setdefault("IPHOTO_RHI_BACKEND", "opengl")
    return run(arguments.output_dir.absolute(), arguments.repetitions, arguments.hold_ms,
               arguments.check_animation, arguments.compatible_pairs,
               timestamp_exe.absolute() if timestamp_exe is not None else None,
               alternate_layouts=arguments.alternate_layouts)


if __name__ == "__main__":
    raise SystemExit(main())
