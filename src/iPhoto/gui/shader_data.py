"""Bounded immutable shader-file bytes, independent of GPU context creation."""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
import hashlib
import os

_SHADER_DIR = Path(__file__).parent / "ui" / "widgets"
ADJUSTED_OPENGL_SHADER_FILES = ("gl_image_viewer.vert", "gl_image_viewer.frag")


def shader_resource_path(filename: str) -> Path:
    # Keep one spelling even when the checkout is reached through a symlink.
    # Resolving it again on a GUI shader load both performs I/O and misses LRU keys.
    return _SHADER_DIR / filename


def program_shader_source(source: str) -> str:
    """Namespace test binaries without altering production shaders or driver settings."""
    if not os.environ.get("IPHOTO_PREVIEW_BENCHMARK_PLAN"):
        return source
    namespace = os.environ.get("IPHOTO_PREVIEW_SHADER_CACHE_NAMESPACE", "")
    if not namespace:
        return source
    digest = hashlib.sha256(namespace.encode()).hexdigest()
    return source + "\n// iPhotron isolated benchmark " + digest + "\n"


@lru_cache(maxsize=16)
def shader_bytes(path: Path) -> bytes:
    """App resources are immutable for a process; GPU objects remain widget-owned."""
    return path.read_bytes()


def warm_preview_shaders(*, adjusted: bool, backend: str) -> None:
    if not adjusted:
        names = ("video_renderer.vert.qsb", "video_renderer.frag.qsb")
    elif backend == "opengl":
        names = ADJUSTED_OPENGL_SHADER_FILES
    else:
        names = (
            "image_viewer_rhi.vert.qsb",
            "image_viewer_rhi.frag.qsb",
            "image_viewer_overlay.vert.qsb",
            "image_viewer_overlay.frag.qsb",
        )
    for name in names:
        shader_bytes(shader_resource_path(name))
