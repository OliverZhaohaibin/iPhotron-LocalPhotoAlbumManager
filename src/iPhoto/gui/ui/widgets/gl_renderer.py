# -*- coding: utf-8 -*-
"""OpenGL renderer used by :class:`GLImageViewer`.

This module isolates all raw OpenGL calls so the widget itself can focus on
state orchestration and Qt event handling.  The renderer loads the GLSL shader
pair, owns the GPU resources (VAO, shader program, texture) and exposes a small
API tailored to the viewer.

Implementation is split across helper modules:

* :mod:`gl_shader_manager` – shader compilation and program lifecycle
* :mod:`gl_texture_manager` – GPU texture upload / deletion
* :mod:`gl_uniform_state` – uniform setter convenience wrappers
* :mod:`gl_offscreen` – off-screen FBO rendering
"""

from __future__ import annotations

from iPhoto.gui.detail_profile import profiled_render_stage

import logging
import math
import sys
from typing import Any, Mapping, Optional

import numpy as np
from PySide6.QtCore import QObject, QPointF, QSize
from PySide6.QtGui import QImage
from OpenGL import GL as gl
from shiboken6.Shiboken import VoidPtr

from ....core.selective_color_resolver import NUM_RANGES, SAT_GATE_LO, SAT_GATE_HI

from .perspective_math import build_perspective_matrix
from .gl_shader_manager import (
    ShaderManager,
)
from .gl_texture_manager import TextureManager
from .gl_uniform_state import UniformState
from .gl_offscreen import render_offscreen_image as _render_offscreen_image

_LOGGER = logging.getLogger(__name__)


class GLRenderer:
    """Encapsulates the OpenGL drawing routine for the viewer texture."""

    def __init__(
        self,
        gl_funcs: Any,
        *,
        parent: Optional[QObject] = None,
    ) -> None:
        self._gl_funcs = gl_funcs
        self._parent = parent

        self._shader_mgr = ShaderManager(gl_funcs, parent=parent)
        self._tex_mgr = TextureManager()
        if getattr(parent, "_profile_scope", None) == "long_press_preview":
            self._tex_mgr._profile_scope = "long_press_preview"
        # UniformState shares the same dict instance populated by ShaderManager
        self._uniform = UniformState(gl_funcs, self._shader_mgr.uniform_locations)
        self._dummy_vao_disabled = False
        self._overlay_vao_disabled = False

    # ------------------------------------------------------------------
    # Backward-compatible attribute access  (used by tests & internals)
    # ------------------------------------------------------------------
    @property
    def _program(self):
        return self._shader_mgr.program

    @_program.setter
    def _program(self, value):
        self._shader_mgr.program = value

    @property
    def _dummy_vao(self):
        return self._shader_mgr.dummy_vao

    @property
    def _uniform_locations(self):
        return self._shader_mgr.uniform_locations

    @property
    def _overlay_program(self):
        return self._shader_mgr.overlay_program

    @property
    def _overlay_vao(self):
        return self._shader_mgr.overlay_vao

    @property
    def _overlay_vbo(self):
        return self._shader_mgr.overlay_vbo

    @property
    def _texture_id(self):
        return self._tex_mgr._texture_id

    @_texture_id.setter
    def _texture_id(self, value):
        self._tex_mgr._texture_id = value

    @property
    def _texture_width(self):
        return self._tex_mgr._texture_width

    @_texture_width.setter
    def _texture_width(self, value):
        self._tex_mgr._texture_width = value

    @property
    def _texture_height(self):
        return self._tex_mgr._texture_height

    @_texture_height.setter
    def _texture_height(self, value):
        self._tex_mgr._texture_height = value

    @property
    def _curve_lut_texture_id(self):
        return self._tex_mgr._curve_lut_texture_id

    @property
    def _levels_lut_texture_id(self):
        return self._tex_mgr._levels_lut_texture_id

    # ------------------------------------------------------------------
    # Resource management
    # ------------------------------------------------------------------
    @profiled_render_stage("gl_resources")
    def initialize_resources(self) -> None:
        """Compile the shader program and set up immutable GL state."""

        self.destroy_resources()
        self._dummy_vao_disabled = False
        self._overlay_vao_disabled = False
        self._shader_mgr.initialize()

    def destroy_resources(self) -> None:
        """Release the shader program, VAO and resident texture."""

        self._tex_mgr.destroy()
        self._shader_mgr.destroy()

    # ------------------------------------------------------------------
    # Texture management  (delegates to TextureManager)
    # ------------------------------------------------------------------
    def upload_texture(self, image: QImage) -> tuple[int, int, int]:
        """Upload *image* to the GPU and return ``(id, width, height)``."""
        return self._tex_mgr.upload_texture(image)

    def upload_still_texture(self, key: object, image: QImage) -> tuple[int, int, int]:
        return self._tex_mgr.upload_still_texture(key, image)

    def activate_still_texture(self, key: object) -> bool:
        return self._tex_mgr.activate_still_texture(key)

    def touch_still_texture(self, key: object) -> bool:
        return self._tex_mgr.touch_still_texture(key)

    def warm_still_texture(self, key: object, image: QImage) -> bool:
        return self._tex_mgr.warm_still_texture(key, image)

    def take_still_upload_result(self) -> dict[str, object] | None:
        return self._tex_mgr.take_still_upload_result()

    def has_still_texture(self, key: object) -> bool:
        return self._tex_mgr.has_still_texture(key)

    def still_residency_bytes(self) -> dict[object, int]:
        """Return diagnostic estimated bytes for resident still textures."""

        return self._tex_mgr.still_residency_bytes()

    def texture_uses_mipmaps(self) -> bool:
        return self._tex_mgr.texture_uses_mipmaps()

    def clear_still_residency(self) -> None:
        self._tex_mgr.clear_still_residency()

    def trim_still_residency(self) -> None:
        self._tex_mgr.trim_still_residency()

    def upload_video_frame(self, frame) -> tuple[int, int]:
        """Upload a decoded video frame directly as shader-readable textures."""

        if self._tex_mgr._profile_scope == "long_press_preview":
            self._tex_mgr._profile_request_generation = self._parent._profile_request_generation
            self._tex_mgr._profile_frame = getattr(self._parent, "_profile_frame", {})
            self._tex_mgr.poll_gpu_timings()
        return self._tex_mgr.upload_video_frame(frame)

    def last_video_upload_pre_rotated(self) -> bool:
        """Return whether the latest fallback upload already applied rotation."""

        return self._tex_mgr.last_video_upload_pre_rotated()

    def delete_texture(self) -> None:
        """Delete the currently bound texture, if any."""
        self._tex_mgr.delete_texture()

    def _delete_curve_lut_texture(self) -> None:
        self._tex_mgr._delete_curve_lut_texture()

    def upload_curve_lut(self, lut_data: np.ndarray) -> None:
        """Upload a 256×3 float32 curve LUT to the GPU."""
        self._tex_mgr.upload_curve_lut(lut_data)

    def _delete_levels_lut_texture(self) -> None:
        self._tex_mgr._delete_levels_lut_texture()

    def upload_levels_lut(self, lut_data: np.ndarray) -> None:
        """Upload a 256×3 float32 levels LUT to the GPU."""
        self._tex_mgr.upload_levels_lut(lut_data)

    def has_texture(self) -> bool:
        """Return ``True`` if a GPU texture is currently resident."""
        return self._tex_mgr.has_texture()

    def has_video_texture(self) -> bool:
        """Return ``True`` when a YUV video texture pair is resident."""

        return self._tex_mgr.has_video_texture()

    def video_metadata(self) -> tuple[int, int, int, int]:
        """Return video metadata for the active texture source."""

        return self._tex_mgr.video_metadata()

    def texture_size(self) -> tuple[int, int]:
        """Return the uploaded texture dimensions as ``(width, height)``."""
        return self._tex_mgr.texture_size()

    # ------------------------------------------------------------------
    # Uniform helpers  (delegates to UniformState)
    # ------------------------------------------------------------------
    def _set_uniform1i(self, name: str, value: int) -> None:
        self._uniform._set_uniform1i(name, value)

    def _set_uniform1f(self, name: str, value: float) -> None:
        self._uniform._set_uniform1f(name, value)

    def _set_uniform2f(self, name: str, x: float, y: float) -> None:
        self._uniform._set_uniform2f(name, x, y)

    def _set_uniform3f(self, name: str, x: float, y: float, z: float) -> None:
        self._uniform._set_uniform3f(name, x, y, z)

    def _set_uniform4f(self, name: str, x: float, y: float, z: float, w: float) -> None:
        self._uniform._set_uniform4f(name, x, y, z, w)

    def _set_uniform_matrix3(self, name: str, matrix: np.ndarray) -> None:
        self._uniform._set_uniform_matrix3(name, matrix)

    # ------------------------------------------------------------------
    # Rendering
    # ------------------------------------------------------------------
    def prepare_draw_state(self, width: int, height: int) -> None:
        """Own every fixed-function state used by the media pass.

        QRhi's compositor and other widgets use this same context. Initialization
        state is not a frame contract; never bind a different framebuffer here.
        """
        gf = self._gl_funcs
        gf.glViewport(0, 0, max(1, int(width)), max(1, int(height)))
        gf.glColorMask(True, True, True, True)
        for capability in (gl.GL_BLEND, gl.GL_DEPTH_TEST, gl.GL_STENCIL_TEST,
                           gl.GL_CULL_FACE, gl.GL_SCISSOR_TEST):
            gf.glDisable(capability)

    @profiled_render_stage("gpu_draw")
    def render(
        self,
        *,
        view_width: float,
        view_height: float,
        scale: float,
        pan: QPointF,
        adjustments: Mapping[str, float],
        time_value: float | None = None,
        img_scale: float = 1.0,
        img_offset: Optional[QPointF] = None,
        logical_tex_size: tuple[float, float] | None = None,
        corner_radius_px: float = 0.0,
    ) -> None:
        """Draw the textured triangle covering the current viewport."""

        if self._program is None:
            raise RuntimeError("Renderer has not been initialised")
        if not self._tex_mgr.has_texture():
            return
        if scale <= 0.0:
            return

        self.prepare_draw_state(int(view_width), int(view_height))
        gf = self._gl_funcs
        diagnose_errors = sys.platform.startswith("linux")

        def _consume_gl_errors() -> list[int]:
            errors: list[int] = []
            while True:
                error = int(gf.glGetError())
                if error == gl.GL_NO_ERROR:
                    break
                errors.append(error)
            return errors

        def _drain_gl_errors(stage: str) -> list[int]:
            if not diagnose_errors:
                return []
            errors = _consume_gl_errors()
            if errors:
                joined = ", ".join(f"0x{value:04X}" for value in errors)
                _LOGGER.warning("OpenGL error %s: %s", stage, joined)
            return errors

        _drain_gl_errors("at render entry")
        if not self._program.bind():
            raise RuntimeError(f"Failed to bind shader program: {self._program.log()}")

        dummy_vao_bound = False
        try:
            if self._dummy_vao is not None and not self._dummy_vao_disabled:
                self._dummy_vao.bind()
                bind_errors = _drain_gl_errors("after VAO bind")
                if bind_errors:
                    self._dummy_vao_disabled = True
                    _LOGGER.warning(
                        "Disabling dummy VAO after bind failure; continuing with default vertex-array state"
                    )
                else:
                    dummy_vao_bound = True

            offset_value = img_offset or QPointF(0.0, 0.0)

            gf.glActiveTexture(gl.GL_TEXTURE0)
            gf.glBindTexture(gl.GL_TEXTURE_2D, int(self._texture_id))
            self._set_uniform1i("uTex", 0)
            has_video_texture = self._tex_mgr.has_video_texture()
            self._set_uniform1i("uSourceKind", 1 if has_video_texture else 0)
            self._set_uniform1i(
                "uTextureHasMipmaps",
                1 if self._tex_mgr.texture_uses_mipmaps() else 0,
            )

            if has_video_texture:
                video_y_tex, video_uv_tex = self._tex_mgr.video_texture_ids()
                gf.glActiveTexture(gl.GL_TEXTURE3)
                gf.glBindTexture(gl.GL_TEXTURE_2D, int(video_y_tex))
                self._set_uniform1i("uVideoYTex", 3)
                gf.glActiveTexture(gl.GL_TEXTURE4)
                gf.glBindTexture(gl.GL_TEXTURE_2D, int(video_uv_tex))
                self._set_uniform1i("uVideoUVTex", 4)
                video_format, video_colorspace, video_transfer, video_range = self._tex_mgr.video_metadata()
            else:
                gf.glActiveTexture(gl.GL_TEXTURE3)
                gf.glBindTexture(gl.GL_TEXTURE_2D, 0)
                self._set_uniform1i("uVideoYTex", 3)
                gf.glActiveTexture(gl.GL_TEXTURE4)
                gf.glBindTexture(gl.GL_TEXTURE_2D, 0)
                self._set_uniform1i("uVideoUVTex", 4)
                video_format, video_colorspace, video_transfer, video_range = (0, 1, 0, 0)

            self._set_uniform1i("uVideoFormat", int(video_format))
            self._set_uniform1i("uVideoColorSpace", int(video_colorspace))
            self._set_uniform1i("uVideoTransfer", int(video_transfer))
            self._set_uniform1i("uVideoRange", int(video_range))

            def adjustment_value(key: str, default: float = 0.0) -> float:
                return float(adjustments.get(key, default))

            self._set_uniform1f("uBrilliance", adjustment_value("Brilliance"))
            self._set_uniform1f("uExposure", adjustment_value("Exposure"))
            self._set_uniform1f("uHighlights", adjustment_value("Highlights"))
            self._set_uniform1f("uShadows", adjustment_value("Shadows"))
            self._set_uniform1f("uBrightness", adjustment_value("Brightness"))
            self._set_uniform1f("uContrast", adjustment_value("Contrast"))
            self._set_uniform1f("uBlackPoint", adjustment_value("BlackPoint"))
            self._set_uniform1f("uSaturation", adjustment_value("Saturation"))
            self._set_uniform1f("uVibrance", adjustment_value("Vibrance"))
            self._set_uniform1f("uColorCast", adjustment_value("Cast"))
            self._set_uniform3f(
                "uGain",
                float(adjustments.get("Color_Gain_R", 1.0)),
                float(adjustments.get("Color_Gain_G", 1.0)),
                float(adjustments.get("Color_Gain_B", 1.0)),
            )
            self._set_uniform4f(
                "uBWParams",
                adjustment_value("BWIntensity"),
                adjustment_value("BWNeutrals"),
                adjustment_value("BWTone"),
                adjustment_value("BWGrain"),
            )
            bw_enabled_value = adjustments.get("BW_Enabled", adjustments.get("BWEnabled", 0.0))
            self._set_uniform1i("uBWEnabled", 1 if bool(bw_enabled_value) else 0)

            # White Balance uniforms
            wb_enabled_value = adjustments.get("WB_Enabled", adjustments.get("WBEnabled", 0.0))
            self._set_uniform1i("uWBEnabled", 1 if bool(wb_enabled_value) else 0)
            self._set_uniform1f("uWBWarmth", adjustment_value("WBWarmth"))
            self._set_uniform1f("uWBTemperature", adjustment_value("WBTemperature"))
            self._set_uniform1f("uWBTint", adjustment_value("WBTint"))

            # Curve LUT texture binding
            curve_enabled_value = adjustments.get("Curve_Enabled", False)
            has_curve_lut_texture = bool(self._curve_lut_texture_id)
            effective_curve_enabled = bool(curve_enabled_value) and has_curve_lut_texture
            self._set_uniform1i("uCurveEnabled", 1 if effective_curve_enabled else 0)
            if has_curve_lut_texture:
                gf.glActiveTexture(gl.GL_TEXTURE1)
                gf.glBindTexture(gl.GL_TEXTURE_2D, int(self._curve_lut_texture_id))
                self._set_uniform1i("uCurveLUT", 1)
            else:
                self._set_uniform1i("uCurveLUT", 0)

            # Levels LUT texture binding
            levels_enabled_value = adjustments.get("Levels_Enabled", False)
            has_levels_lut_texture = bool(self._levels_lut_texture_id)
            effective_levels_enabled = bool(levels_enabled_value) and has_levels_lut_texture
            self._set_uniform1i("uLevelsEnabled", 1 if effective_levels_enabled else 0)
            if has_levels_lut_texture:
                gf.glActiveTexture(gl.GL_TEXTURE2)
                gf.glBindTexture(gl.GL_TEXTURE_2D, int(self._levels_lut_texture_id))
                self._set_uniform1i("uLevelsLUT", 2)
            else:
                self._set_uniform1i("uLevelsLUT", 0)

            # Selective Color uniforms
            sc_enabled_value = adjustments.get("SelectiveColor_Enabled", False)
            self._set_uniform1i("uSCEnabled", 1 if bool(sc_enabled_value) else 0)

            # Definition uniform – maps UI [0, 1] to internal [0, 0.2]
            def_enabled_value = adjustments.get("Definition_Enabled", False)
            def_value = float(adjustments.get("Definition_Value", 0.0))
            effective_def = def_value * 0.2 if bool(def_enabled_value) else 0.0
            self._set_uniform1f("uDefinition", effective_def)

            # Denoise uniform – pass amount directly to shader
            dn_enabled_value = adjustments.get("Denoise_Enabled", False)
            dn_amount = float(adjustments.get("Denoise_Amount", 0.0))
            effective_denoise = dn_amount if bool(dn_enabled_value) else 0.0
            self._set_uniform1f("uDenoiseAmount", effective_denoise)

            # Sharpen uniforms
            sh_enabled_value = adjustments.get("Sharpen_Enabled", False)
            if bool(sh_enabled_value):
                sh_intensity = float(adjustments.get("Sharpen_Intensity", 0.0))
                sh_edges = float(adjustments.get("Sharpen_Edges", 0.0))
                sh_falloff = float(adjustments.get("Sharpen_Falloff", 0.0))
            else:
                sh_intensity = 0.0
                sh_edges = 0.0
                sh_falloff = 0.0
            self._set_uniform1f("uSharpenIntensity", sh_intensity)
            self._set_uniform1f("uSharpenEdges", sh_edges)
            self._set_uniform1f("uSharpenFalloff", sh_falloff)

            # Vignette uniforms
            vig_enabled_value = adjustments.get("Vignette_Enabled", False)
            if bool(vig_enabled_value):
                vig_strength = float(adjustments.get("Vignette_Strength", 0.0))
                vig_radius = float(adjustments.get("Vignette_Radius", 0.50))
                vig_softness_ui = float(adjustments.get("Vignette_Softness", 0.0))
                # Map UI softness [0,1] → actual softness [0.1,1.0]
                vig_softness = 0.1 + max(0.0, min(1.0, vig_softness_ui)) * 0.9
            else:
                vig_strength = 0.0
                vig_radius = 0.50
                vig_softness = 0.1
            self._set_uniform1f("uVignetteStrength", vig_strength)
            self._set_uniform1f("uVignetteRadius", vig_radius)
            self._set_uniform1f("uVignetteSoftness", vig_softness)
            sc_ranges = adjustments.get("SelectiveColor_Ranges")
            selective_color_u0 = np.zeros((NUM_RANGES, 4), dtype=np.float32)
            selective_color_u1 = np.zeros((NUM_RANGES, 4), dtype=np.float32)
            if isinstance(sc_ranges, list) and len(sc_ranges) == NUM_RANGES:
                for idx, rng in enumerate(sc_ranges):
                    if isinstance(rng, (list, tuple)) and len(rng) >= 5:
                        center = float(rng[0])
                        range_slider = float(np.clip(rng[1], 0.0, 1.0))
                        deg = 5.0 + (70.0 - 5.0) * range_slider
                        width_hue = float(np.clip(deg / 360.0, 0.001, 0.5))
                        selective_color_u0[idx] = [
                            center,
                            width_hue,
                            float(rng[2]),
                            float(rng[3]),
                        ]
                        selective_color_u1[idx] = [
                            float(rng[4]),
                            SAT_GATE_LO,
                            SAT_GATE_HI,
                            1.0,
                        ]
            for idx in range(NUM_RANGES):
                self._set_uniform4f(
                    f"uSCRange0[{idx}]",
                    *selective_color_u0[idx],
                )
                self._set_uniform4f(
                    f"uSCRange1[{idx}]",
                    *selective_color_u1[idx],
                )

            if time_value is not None:
                self._set_uniform1f("uTime", time_value)

            safe_scale = max(scale, 1e-6)
            safe_img_scale = max(img_scale, 1e-6)
            self._set_uniform1f("uScale", safe_scale)
            self._set_uniform2f("uViewSize", max(view_width, 1.0), max(view_height, 1.0))

            # CRITICAL: uTexSize must match ViewTransformController's coordinate space.
            logical_w: float
            logical_h: float
            if logical_tex_size is None:
                rotate_steps_val = int(float(adjustments.get("Crop_Rotate90", 0.0))) % 4
                if rotate_steps_val % 2 == 1:
                    logical_w = float(self._texture_height)
                    logical_h = float(self._texture_width)
                else:
                    logical_w = float(self._texture_width)
                    logical_h = float(self._texture_height)
            else:
                logical_w, logical_h = logical_tex_size

            safe_logical_w = float(max(1.0, logical_w))
            safe_logical_h = float(max(1.0, logical_h))
            self._set_uniform2f("uTexSize", safe_logical_w, safe_logical_h)

            self._set_uniform2f("uPan", float(pan.x()), float(pan.y()))
            self._set_uniform1f("uImgScale", safe_img_scale)
            self._set_uniform2f(
                "uImgOffset",
                float(offset_value.x()),
                float(offset_value.y()),
            )
            self._set_uniform1f("uCornerRadius", max(0.0, float(corner_radius_px)))

            # Pass crop parameters to shader
            self._set_uniform1f("uCropCX", adjustment_value("Crop_CX", 0.5))
            self._set_uniform1f("uCropCY", adjustment_value("Crop_CY", 0.5))
            self._set_uniform1f("uCropW", adjustment_value("Crop_W", 1.0))
            self._set_uniform1f("uCropH", adjustment_value("Crop_H", 1.0))
            straighten_value = adjustment_value("Crop_Straighten", 0.0)
            rotate_steps = int(float(adjustments.get("Crop_Rotate90", 0.0)))
            flip_enabled = bool(adjustments.get("Crop_FlipH", False))

            self._set_uniform1i("uRotate90", rotate_steps % 4)

            logical_aspect_ratio = logical_w / logical_h
            if not math.isfinite(logical_aspect_ratio) or logical_aspect_ratio <= 1e-6:
                logical_aspect_ratio = 1.0

            perspective_matrix = build_perspective_matrix(
                adjustment_value("Perspective_Vertical", 0.0),
                adjustment_value("Perspective_Horizontal", 0.0),
                image_aspect_ratio=logical_aspect_ratio,
                straighten_degrees=straighten_value,
                rotate_steps=0,
                flip_horizontal=flip_enabled,
            )
            self._set_uniform3f("uPerspectiveRow0", *perspective_matrix[0])
            self._set_uniform3f("uPerspectiveRow1", *perspective_matrix[1])
            self._set_uniform3f("uPerspectiveRow2", *perspective_matrix[2])
            self._set_uniform1i("uTextureOriginTopLeft", 0)

            _drain_gl_errors("before glDrawArrays")
            if has_video_texture:
                self._tex_mgr.poll_gpu_timings()
                with self._tex_mgr.measure_gpu("video_draw_gpu"):
                    gf.glDrawArrays(gl.GL_TRIANGLES, 0, 3)
            else:
                gf.glDrawArrays(gl.GL_TRIANGLES, 0, 3)
            _drain_gl_errors("from glDrawArrays")
        finally:
            if dummy_vao_bound and self._dummy_vao is not None:
                self._dummy_vao.release()
            self._program.release()
            _drain_gl_errors("during render cleanup")

    def draw_crop_overlay(
        self,
        *,
        view_width: float,
        view_height: float,
        crop_rect: Mapping[str, float],
        faded: bool = False,
    ) -> None:
        """Render the semi-transparent crop mask and interactive handles."""

        try:
            vw = float(view_width)
            vh = float(view_height)
        except (TypeError, ValueError):
            return
        if not math.isfinite(vw) or not math.isfinite(vh) or vw <= 0.0 or vh <= 0.0:
            return

        def _finite_rect_value(key: str, fallback: float) -> float | None:
            try:
                value = float(crop_rect.get(key, fallback))
            except (TypeError, ValueError):
                return None
            return value if math.isfinite(value) else None

        left = _finite_rect_value("left", 0.0)
        right = _finite_rect_value("right", vw)
        top = _finite_rect_value("top", 0.0)
        bottom = _finite_rect_value("bottom", vh)
        if left is None or right is None or top is None or bottom is None:
            return
        left, right = sorted((left, right))
        top, bottom = sorted((top, bottom))
        left = min(max(left, 0.0), vw)
        right = min(max(right, 0.0), vw)
        top = min(max(top, 0.0), vh)
        bottom = min(max(bottom, 0.0), vh)
        if right <= left or bottom <= top:
            return

        self._shader_mgr.ensure_overlay()
        program = self._overlay_program
        vao = self._overlay_vao
        gf = self._gl_funcs

        alpha = 1.0 if faded else 0.55
        overlay_colour = (0.0, 0.0, 0.0, alpha)
        border_colour = (1.0, 0.85, 0.2, 1.0)

        def _viewport_rect_to_clip(
            rect: tuple[float, float, float, float]
        ) -> np.ndarray:
            """Convert a viewport-space rectangle into interleaved clip coordinates."""

            left_px, top_px, right_px, bottom_px = rect
            left_px = min(max(left_px, 0.0), vw)
            right_px = min(max(right_px, 0.0), vw)
            top_px = min(max(top_px, 0.0), vh)
            bottom_px = min(max(bottom_px, 0.0), vh)
            if right_px <= left_px or bottom_px <= top_px:
                return np.empty(0, dtype=np.float32)
            points = [
                (left_px, top_px),
                (right_px, top_px),
                (right_px, bottom_px),
                (left_px, bottom_px),
            ]
            coords: list[float] = []
            for px, py in points:
                x_ndc = (2.0 * px / vw) - 1.0
                y_ndc = 1.0 - (2.0 * py / vh)
                coords.extend((x_ndc, y_ndc))
            return np.array(coords, dtype=np.float32)

        def _draw(
            vertices: np.ndarray, mode: int, colour: tuple[float, float, float, float]
        ) -> None:
            """Upload *vertices* and issue a draw call with the provided colour."""

            if vertices.size == 0:
                return
            program.setUniformValue("uColor", *colour)
            bind_buffer = getattr(gf, "glBindBuffer", gl.glBindBuffer)
            buffer_data = getattr(gf, "glBufferData", gl.glBufferData)
            bind_buffer(gl.GL_ARRAY_BUFFER, int(self._overlay_vbo))
            buffer_data(gl.GL_ARRAY_BUFFER, vertices.nbytes, vertices, gl.GL_DYNAMIC_DRAW)
            gf.glEnableVertexAttribArray(0)
            gf.glVertexAttribPointer(0, 2, gl.GL_FLOAT, False, 0, VoidPtr(0))
            gf.glDrawArrays(mode, 0, int(vertices.size // 2))
            gf.glDisableVertexAttribArray(0)
            bind_buffer(gl.GL_ARRAY_BUFFER, 0)

        gf.glDisable(gl.GL_DEPTH_TEST)
        gf.glDisable(gl.GL_CULL_FACE)
        gf.glDisable(gl.GL_SCISSOR_TEST)
        gf.glEnable(gl.GL_BLEND)
        gf.glBlendFunc(gl.GL_SRC_ALPHA, gl.GL_ONE_MINUS_SRC_ALPHA)
        gf.glColorMask(True, True, True, False)

        if not program.bind():
            gf.glColorMask(True, True, True, True)
            gf.glDisable(gl.GL_BLEND)
            return

        bound_vao = None

        def _drain_errors() -> list[int]:
            errors: list[int] = []
            while True:
                error = int(gf.glGetError())
                if error == gl.GL_NO_ERROR:
                    break
                errors.append(error)
            return errors

        def _bind_vao(candidate, label: str) -> bool:
            if candidate is None:
                return False
            if sys.platform.startswith("linux"):
                _drain_errors()
            try:
                candidate.bind()
            except Exception:
                _LOGGER.warning("Failed to bind %s crop overlay VAO", label, exc_info=True)
                return False
            if sys.platform.startswith("linux"):
                bind_errors = _drain_errors()
                if bind_errors:
                    joined = ", ".join(f"0x{value:04X}" for value in bind_errors)
                    _LOGGER.warning("OpenGL error after %s crop overlay VAO bind: %s", label, joined)
                    try:
                        candidate.release()
                    except Exception:
                        pass
                    return False
            return True

        try:
            if vao is not None and not self._overlay_vao_disabled:
                if _bind_vao(vao, "overlay"):
                    bound_vao = vao
                else:
                    self._overlay_vao_disabled = True
                    _LOGGER.warning(
                        "Disabling overlay VAO after bind failure; trying main VAO fallback"
                    )
            if bound_vao is None and self._dummy_vao is not None and self._dummy_vao is not vao:
                if _bind_vao(self._dummy_vao, "fallback"):
                    bound_vao = self._dummy_vao

            quads = [
                (0.0, 0.0, vw, top),
                (0.0, bottom, vw, vh),
                (0.0, top, left, bottom),
                (right, top, vw, bottom),
            ]
            for quad in quads:
                vertices = _viewport_rect_to_clip(quad)
                _draw(vertices, gl.GL_TRIANGLE_FAN, overlay_colour)

            if not faded:
                border = 2.0
                border_rects = [
                    (left, top, right, top + border),
                    (left, bottom - border, right, bottom),
                    (left, top, left + border, bottom),
                    (right - border, top, right, bottom),
                ]
                for rect in border_rects:
                    vertices = _viewport_rect_to_clip(rect)
                    _draw(vertices, gl.GL_TRIANGLE_FAN, border_colour)

                handle_size = 7.0
                corner_positions = [
                    (left, top),
                    (right, top),
                    (right, bottom),
                    (left, bottom),
                ]
                for cx, cy in corner_positions:
                    square = (
                        cx - handle_size,
                        cy - handle_size,
                        cx + handle_size,
                        cy + handle_size,
                    )
                    vertices = _viewport_rect_to_clip(square)
                    _draw(vertices, gl.GL_TRIANGLE_FAN, border_colour)

                edge_half_length = 16.0
                edge_half_thickness = 3.0
                horizontal_edges = [
                    ((left + right) * 0.5, top),
                    ((left + right) * 0.5, bottom),
                ]
                vertical_edges = [
                    (left, (top + bottom) * 0.5),
                    (right, (top + bottom) * 0.5),
                ]
                for cx, cy in horizontal_edges:
                    rect = (
                        cx - edge_half_length,
                        cy - edge_half_thickness,
                        cx + edge_half_length,
                        cy + edge_half_thickness,
                    )
                    vertices = _viewport_rect_to_clip(rect)
                    _draw(vertices, gl.GL_TRIANGLE_FAN, border_colour)
                for cx, cy in vertical_edges:
                    rect = (
                        cx - edge_half_thickness,
                        cy - edge_half_length,
                        cx + edge_half_thickness,
                        cy + edge_half_length,
                    )
                    vertices = _viewport_rect_to_clip(rect)
                    _draw(vertices, gl.GL_TRIANGLE_FAN, border_colour)
        finally:
            if bound_vao is not None:
                bound_vao.release()
            program.release()
            gf.glColorMask(True, True, True, True)
            gf.glDisable(gl.GL_BLEND)

    # ------------------------------------------------------------------
    # Off-screen rendering  (delegates to gl_offscreen module)
    # ------------------------------------------------------------------
    def render_offscreen_image(
        self,
        image: QImage,
        adjustments: Mapping[str, float],
        target_size: QSize,
        time_base: float = 0.0,
    ) -> QImage:
        """Render the image into an off-screen framebuffer.

        Parameters
        ----------
        image:
            Source image to render.
        adjustments:
            Mapping of shader uniform values to apply during rendering.
        target_size:
            Final size of the rendered preview. The method clamps the width
            and height to at least one pixel to avoid driver errors.
        time_base:
            Time base for animated effects (default: 0.0).

        Returns
        -------
        QImage
            CPU-side image containing the rendered frame, converted to Format_ARGB32.
        """
        return _render_offscreen_image(self, image, adjustments, target_size, time_base)
