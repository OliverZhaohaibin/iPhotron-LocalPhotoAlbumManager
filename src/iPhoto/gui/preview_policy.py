"""Private benchmark ablations; normal desktop use always enables the final path."""

import os
import sys


def preview_variant() -> str:
    if not os.environ.get("IPHOTO_PREVIEW_BENCHMARK_PLAN"):
        return "final"
    value = os.environ.get("IPHOTO_PREVIEW_BENCHMARK_VARIANT", "final").lower()
    if value not in {"baseline", "a", "b", "c", "final"}:
        raise ValueError("Unknown preview benchmark variant")
    return value


def speculative_media_enabled() -> bool:
    return preview_variant() in {"a", "final"}


def immediate_feedback_enabled() -> bool:
    return preview_variant() in {"c", "final"}


def cached_programs_enabled() -> bool:
    return preview_variant() in {"b", "final"}


def windows_early_source_enabled() -> bool:
    if (
        sys.platform != "win32"
        or os.environ.get("IPHOTO_WINDOWS_PREVIEW_EARLY_SOURCE", "1") == "0"
        or os.environ.get("IPHOTO_WINDOWS_THREADED_PREVIEW", "0") == "1"
        or os.environ.get("IPHOTO_PREVIEW_BACKEND", "auto").lower() == "raster"
        or not speculative_media_enabled()
    ):
        return False
    from PySide6.QtGui import QGuiApplication
    from .render_backend import selected_rhi_backend_name

    return QGuiApplication.platformName() == "windows" and selected_rhi_backend_name() == "opengl"
