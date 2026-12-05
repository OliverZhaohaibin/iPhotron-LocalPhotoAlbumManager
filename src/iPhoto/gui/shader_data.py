"""Bounded immutable shader-file bytes, independent of GPU context creation."""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path

_SHADER_DIR = Path(__file__).parent / "ui" / "widgets"


@lru_cache(maxsize=16)
def shader_bytes(path: Path) -> bytes:
    """App resources are immutable for a process; GPU objects remain widget-owned."""
    return path.read_bytes()


def warm_preview_shaders(*, adjusted: bool, backend: str) -> None:
    if not adjusted:
        names = ("video_renderer.vert.qsb", "video_renderer.frag.qsb")
    elif backend == "opengl":
        names = ("gl_image_viewer.vert", "gl_image_viewer.frag")
    else:
        names = (
            "image_viewer_rhi.vert.qsb",
            "image_viewer_rhi.frag.qsb",
            "image_viewer_overlay.vert.qsb",
            "image_viewer_overlay.frag.qsb",
        )
    for name in names:
        shader_bytes(_SHADER_DIR / name)
