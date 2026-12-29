"""Opt-in measurements and candidate selection for native preview benchmarks."""

import os
import sys

from shiboken6.Shiboken import getCppPointer

from iPhoto.gui.detail_profile import detail_profile_enabled, emit_detail_event


def preview_experiment_enabled(name: str) -> bool:
    return sys.platform == "win32" and name in os.environ.get("IPHOTO_PREVIEW_EXPERIMENTS", "").split(",")


def profile_video_frame(owner, frame, media_generation: int, content_serial: int) -> None:
    if getattr(owner, "_profile_scope", None) != "long_press_preview" or not detail_profile_enabled():
        return
    fmt = frame.surfaceFormat() if hasattr(frame, "surfaceFormat") else frame.format
    owner._profile_frame = {
        "media_generation": media_generation,
        "content_serial": content_serial,
        "surface": id(owner),
        "frame_size": (fmt.frameWidth(), fmt.frameHeight()),
        "pixel_format": getattr(fmt.pixelFormat(), "name", "unknown"),
    }


def profile_render_target(owner, rhi, size, cb) -> None:
    generation = owner._profile_request_generation
    color_texture = owner.colorTexture()
    target = (
        getCppPointer(rhi)[0] if rhi is not None else 0,
        getCppPointer(color_texture)[0] if color_texture is not None else 0,
        size.width(), size.height(),
    )
    if target != getattr(owner, "_profile_last_target", None):
        owner._profile_last_target = target
        emit_detail_event(
            "preview_render_target", generation=generation, workflow="long_press_preview",
            surface=id(owner), rhi=target[0], color_texture=target[1], pixel_size=target[2:],
        )
    if preview_experiment_enabled("gpu-timing"):
        elapsed = cb.lastCompletedGpuTime()
        if elapsed > 0:
            emit_detail_event(
                "preview_qrhi_last_completed_frame_end", generation=generation, workflow="long_press_preview",
                duration_ms=elapsed * 1000, surface=id(owner),
            )
