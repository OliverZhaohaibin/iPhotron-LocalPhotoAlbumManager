# -*- coding: utf-8 -*-
"""Shader compilation and program management for the GL renderer."""

from __future__ import annotations

from iPhoto.gui.detail_profile import profiled_render_stage, render_stage

import logging
from ctypes import c_uint
from typing import Optional

from OpenGL import GL as gl
from iPhoto.gui.shader_data import (
    ADJUSTED_OPENGL_SHADER_FILES,
    program_shader_source,
    shader_bytes,
    shader_resource_path,
)
from iPhoto.gui.preview_policy import cached_programs_enabled

from PySide6.QtCore import QObject
from PySide6.QtOpenGL import (
    QOpenGLShader,
    QOpenGLShaderProgram,
)

from ....core.selective_color_resolver import NUM_RANGES

_LOGGER = logging.getLogger(__name__)


class _RawVertexArrayObject:
    """Minimal VAO wrapper backed by raw OpenGL calls.

    ``QOpenGLVertexArrayObject`` can be unreliable inside ``QRhiWidget``
    ``beginExternal()`` rendering on some Linux drivers. A raw VAO keeps the
    core-profile full-screen triangle path portable while preserving the
    small ``bind()/release()/destroy()`` API used elsewhere in the renderer.
    """

    def __init__(self, gl_funcs) -> None:
        self._gl_funcs = gl_funcs
        self._vao_id: int = 0

    def create(self) -> bool:
        gen_vertex_arrays = getattr(self._gl_funcs, "glGenVertexArrays", None)
        if callable(gen_vertex_arrays):
            vao_ids = (c_uint * 1)()
            gen_vertex_arrays(1, vao_ids)
            self._vao_id = int(vao_ids[0])
        else:
            created = gl.glGenVertexArrays(1)
            if isinstance(created, (tuple, list)):
                created = created[0]
            self._vao_id = int(created)
        return self._vao_id != 0

    def isCreated(self) -> bool:
        return self._vao_id != 0

    def bind(self) -> None:
        if self._vao_id:
            self._gl_funcs.glBindVertexArray(self._vao_id)

    def release(self) -> None:
        self._gl_funcs.glBindVertexArray(0)

    def destroy(self) -> None:
        if not self._vao_id:
            return
        delete_vertex_arrays = getattr(self._gl_funcs, "glDeleteVertexArrays", None)
        vao_ids = (c_uint * 1)(int(self._vao_id))
        if callable(delete_vertex_arrays):
            delete_vertex_arrays(1, vao_ids)
        else:
            gl.glDeleteVertexArrays(1, vao_ids)
        self._vao_id = 0


_OVERLAY_VERTEX_SHADER = """
#version 330 core
layout(location = 0) in vec2 aPos;
void main() {
    gl_Position = vec4(aPos, 0.0, 1.0);
}
"""


_OVERLAY_FRAGMENT_SHADER = """
#version 330 core
out vec4 FragColor;
uniform vec4 uColor;
void main() {
    FragColor = uColor;
}
"""


_SELECTIVE_COLOR_UNIFORM_NAMES = tuple(
    f"uSCRange0[{idx}]" for idx in range(NUM_RANGES)
) + tuple(
    f"uSCRange1[{idx}]" for idx in range(NUM_RANGES)
)


_UNIFORM_NAMES = (
    "uTex",
    "uSourceKind",
    "uTextureHasMipmaps",
    "uVideoYTex",
    "uVideoUVTex",
    "uVideoFormat",
    "uVideoColorSpace",
    "uVideoTransfer",
    "uVideoRange",
    "uBrilliance",
    "uExposure",
    "uHighlights",
    "uShadows",
    "uBrightness",
    "uContrast",
    "uBlackPoint",
    "uSaturation",
    "uVibrance",
    "uColorCast",
    "uGain",
    "uBWParams",
    "uBWEnabled",
    "uCurveLUT",
    "uCurveEnabled",
    "uLevelsLUT",
    "uLevelsEnabled",
    "uWBWarmth",
    "uWBTemperature",
    "uWBTint",
    "uWBEnabled",
    "uTime",
    "uViewSize",
    "uTexSize",
    "uScale",
    "uPan",
    "uImgScale",
    "uImgOffset",
    "uCornerRadius",
    "uCropCX",
    "uCropCY",
    "uCropW",
    "uCropH",
    "uPerspectiveRow0",
    "uPerspectiveRow1",
    "uPerspectiveRow2",
    "uRotate90",
    "uTextureOriginTopLeft",
    *_SELECTIVE_COLOR_UNIFORM_NAMES,
    "uSCEnabled",
    "uDefinition",
    "uDenoiseAmount",
    "uSharpenIntensity",
    "uSharpenEdges",
    "uSharpenFalloff",
    "uVignetteStrength",
    "uVignetteRadius",
    "uVignetteSoftness",
)


def _load_shader_source(filename: str) -> str:
    """Return the GLSL source stored alongside this module."""

    shader_path = shader_resource_path(filename)
    try:
        return shader_bytes(shader_path).decode("utf-8")
    except OSError as exc:
        raise RuntimeError(f"Failed to load shader '{filename}': {exc}") from exc


class ShaderManager:
    """Owns the main and overlay shader programs, VAOs, and uniform location cache."""

    def __init__(
        self,
        gl_funcs,
        *,
        parent: Optional[QObject] = None,
    ) -> None:
        self._gl_funcs = gl_funcs
        self._parent = parent
        self.program: Optional[QOpenGLShaderProgram] = None
        self.dummy_vao: Optional[_RawVertexArrayObject] = None
        self.uniform_locations: dict[str, int] = {}
        self.overlay_program: Optional[QOpenGLShaderProgram] = None
        self.overlay_vao: Optional[_RawVertexArrayObject] = None
        self.overlay_vbo: int = 0

    @profiled_render_stage("shader_programs")
    def initialize(self) -> None:
        """Compile shaders, create VAOs, and cache uniform locations."""

        self.destroy()

        with render_stage(self._parent, "shader_source"):
            vert_source, frag_source = map(_load_shader_source, ADJUSTED_OPENGL_SHADER_FILES)
        program = self._create_program(vert_source, frag_source, "main")

        self.program = program
        gf = self._gl_funcs

        with render_stage(self._parent, "vao_resources"):
            vao = _RawVertexArrayObject(gf)
            vao.create()
            self.dummy_vao = vao if vao.isCreated() else None

            gf.glDisable(gl.GL_DEPTH_TEST)
            gf.glDisable(gl.GL_CULL_FACE)
            gf.glDisable(gl.GL_BLEND)

        with render_stage(self._parent, "main_program_first_bind"):
            program.bind()
        try:
            with render_stage(self._parent, "uniform_locations"):
                for name in _UNIFORM_NAMES:
                    self.uniform_locations[name] = program.uniformLocation(name)
        finally:
            program.release()

        if not cached_programs_enabled():
            self.ensure_overlay()

    def _create_program(self, vertex: str, fragment: str, label: str):
        # Qt owns binary validation and ordinary compilation on a cache miss.
        # A failed cacheable link gets one fresh, fully diagnosed source retry.
        cacheable = cached_programs_enabled()
        for use_cache in ((True, False) if cacheable else (False,)):
            program = QOpenGLShaderProgram(self._parent)
            success = True
            for kind, name, source in ((QOpenGLShader.Vertex, "vertex", vertex),
                                       (QOpenGLShader.Fragment, "fragment", fragment)):
                stage = f"{label}_{name}_shader_" + ("register" if use_cache else "compile")
                with render_stage(self._parent, stage):
                    add = (program.addCacheableShaderFromSourceCode if use_cache
                           else program.addShaderFromSourceCode)
                    if not add(kind, program_shader_source(source)):
                        _LOGGER.error("%s %s shader failed (cacheable=%s): %s",
                                      label, name, use_cache, program.log())
                        success = False
                        break
            if success:
                with render_stage(self._parent, label + "_program_link"):
                    success = program.link()
                if not success:
                    _LOGGER.error("%s shader program link failed (cacheable=%s): %s",
                                  label, use_cache, program.log())
            if success:
                return program
            program.removeAllShaders()
            program.deleteLater()
        raise RuntimeError(f"Unable to compile/link {label} shader program")

    @profiled_render_stage("overlay_program_resources")
    def ensure_overlay(self) -> None:
        """Allocate crop-only resources on their first draw in the owning context."""
        if self.overlay_program is not None:
            return
        self.overlay_program = self._create_program(
            _OVERLAY_VERTEX_SHADER, _OVERLAY_FRAGMENT_SHADER, "overlay")
        overlay_vao = _RawVertexArrayObject(self._gl_funcs)
        overlay_vao.create()
        self.overlay_vao = overlay_vao if overlay_vao.isCreated() else None
        buffer_id = gl.glGenBuffers(1)
        if isinstance(buffer_id, (tuple, list)):
            buffer_id = buffer_id[0]
        self.overlay_vbo = int(buffer_id)

    def destroy(self) -> None:
        """Release shader programs, VAOs, and the overlay VBO."""

        if self.dummy_vao is not None:
            self.dummy_vao.destroy()
            self.dummy_vao = None
        if self.program is not None:
            self.program.removeAllShaders()
            self.program.deleteLater()
            self.program = None
        self.uniform_locations.clear()
        if self.overlay_vao is not None:
            self.overlay_vao.destroy()
            self.overlay_vao = None
        if self.overlay_program is not None:
            self.overlay_program.removeAllShaders()
            self.overlay_program.deleteLater()
            self.overlay_program = None
        if self.overlay_vbo:
            gl.glDeleteBuffers(1, (c_uint * 1)(int(self.overlay_vbo)))
            self.overlay_vbo = 0
