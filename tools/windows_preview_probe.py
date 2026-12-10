#!/usr/bin/env python3
"""Check real Windows preview handoffs and alpha corners with synthetic media.

Desktop captures do not force a QRhi draw. This is source-level functional
evidence; use the Gallery benchmark separately for gestures and performance.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tools.windows_fullscreen_probe import capture_visible_regions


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


def run(output: Path, repetitions: int, hold_ms: int) -> int:
    if sys.platform != "win32":
        raise RuntimeError("This probe requires a visible Windows desktop")
    output.mkdir(parents=True, exist_ok=False)
    from iPhoto.utils.ffmpeg import _run_command

    media = (("red", 320, 240), ("lime", 240, 320), ("blue", 320, 180))
    for color, width, height in media:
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
                str(output / f"{color}.mp4"),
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
        def _show_feedback_host(self):
            opening = self._feedback_host is self and not self.isVisible()
            super()._show_feedback_host()
            if opening:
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
    samples, errors, snapshots = [], [], []
    state = {"generation": 0, "revealed": False, "finished": False}
    backgrounds = ("#f5f0d0", "#262b38", "#bfa36b")
    thumbnails = ((255, 0, 255), (0, 255, 255), (255, 255, 0))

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

        previous = (generation - 2) % len(thumbnails)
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

    def capture():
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
            requested_samples=repetitions,
            samples=samples,
            errors=errors,
            closed_snapshots=snapshots,
        )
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
        window.close_preview(False)
        snapshot()
        samples.append(
            dict(
                generation=state["generation"],
                profile=state["profile"],
                background=host.color.name(),
                reveal_ms=state["reveal_ms"],
                matching_captures=state["matching_captures"],
                opening_checked=state["opening_checked"],
            )
        )
        if len(samples) % 10 == 0:
            print(f"completed={len(samples)} errors={len(errors)}", flush=True)
        QTimer.singleShot(100, next_sample)

    def revealed(generation):
        if generation != state["generation"] or state["revealed"]:
            fail("duplicate_or_stale_reveal", event_generation=generation)
            return
        state["revealed"] = True
        state["reveal_ms"] = (time.perf_counter() - state["started"]) * 1000
        state["shadow_generations"] = window._rhi_popup._shadow_cache.generations
        QTimer.singleShot(hold_ms, close_sample)

    window.mediaPresented.connect(revealed)
    window.playbackUnavailable.connect(lambda _g: (fail("playback_unavailable"), finish()))
    deadline.timeout.connect(lambda: (fail("request_timeout"), finish()))

    def start_sample():
        generation = state["generation"]
        index = (generation - 1) % 3
        color, width, height = media[index]
        source = output / f"{color}.mp4"
        adjustments = {"Exposure": 0.2} if index == 1 else {}
        profile = ("raw", "edited", "live_motion")[index]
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
            "live_motion" if index == 2 else "video",
            AssetSourceIdentity.create(source),
            workflow="long_press_preview",
        )
        state.update(
            channel=index,
            profile=profile,
            started=time.perf_counter(),
            revealed=False,
            matching_captures=0,
            errors_at_start=len(errors),
            failure_saved=False,
            opening_checked=False,
        )
        placeholder = QPixmap(320, 240)
        placeholder.fill(QColor(*thumbnails[index]))
        center = host.mapToGlobal(host.rect().center() + QPoint(80 * (index - 1), 0))
        window.show_placeholder(
            placeholder,
            QRect(center.x() - 40, center.y() - 40, 80, 80),
            request_generation=generation,
            defer_show=True,
        )
        window.prepare_preview(prepared, transaction)
        window.activate_preview(generation)
        popup = window._rhi_popup
        for surface in (popup._video_area.renderer, popup._video_area.edit_viewer):
            if not surface.testAttribute(Qt.WidgetAttribute.WA_AlwaysStackOnTop):
                fail("transparent_surface_stacking_changed")
        deadline.start(10000)
        capture_timer.start()

    def next_sample():
        if len(samples) >= repetitions:
            finish()
            return
        state["generation"] += 1
        background_index = state["generation"] - 1 + (state["generation"] - 1) // 3
        host.color = QColor(backgrounds[background_index % len(backgrounds)])
        host.update()
        QTimer.singleShot(80, start_sample)

    QTimer.singleShot(150, next_sample)
    return app.exec()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--repetitions", type=int, default=30)
    parser.add_argument("--hold-ms", type=int, default=200)
    arguments = parser.parse_args()
    if arguments.repetitions < 1 or arguments.hold_ms < 100:
        parser.error("repetitions must be positive and hold-ms must be at least 100")
    os.environ.setdefault("IPHOTO_RHI_BACKEND", "opengl")
    return run(arguments.output_dir.absolute(), arguments.repetitions, arguments.hold_ms)


if __name__ == "__main__":
    raise SystemExit(main())
