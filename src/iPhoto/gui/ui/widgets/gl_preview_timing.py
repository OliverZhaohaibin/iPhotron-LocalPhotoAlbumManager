"""Asynchronous GL timestamps for the opt-in preview profiler."""

from collections import deque
from contextlib import contextmanager
from ctypes import byref, c_uint64

from OpenGL import GL as gl
from OpenGL.error import GLError, NullFunctionError
from OpenGL.raw.GL.VERSION.GL_3_3 import glGetQueryObjectui64v

from iPhoto.gui.detail_profile import emit_detail_event


class PreviewGpuTiming:
    def __init__(self) -> None:
        self.pending = deque()
        self.supported = bool(gl.glQueryCounter and glGetQueryObjectui64v)

    @contextmanager
    def measure(self, name, generation, fields):
        if not self.supported or len(self.pending) >= 96:
            yield
            return
        try:
            queries = gl.glGenQueries(2)
        except (GLError, NullFunctionError):
            self.supported = False
            yield
            return
        try:
            gl.glQueryCounter(int(queries[0]), gl.GL_TIMESTAMP)
        except (GLError, NullFunctionError):
            gl.glDeleteQueries(2, queries)
            self.supported = False
            yield
            return
        try:
            yield
        finally:
            try:
                gl.glQueryCounter(int(queries[1]), gl.GL_TIMESTAMP)
            except (GLError, NullFunctionError):
                gl.glDeleteQueries(2, queries)
                self.supported = False
            else:
                self.pending.append((queries, name, generation, fields))

    def poll(self) -> None:
        while self.pending:
            queries, name, generation, fields = self.pending[0]
            start_id, end_id = map(int, queries)
            if not gl.glGetQueryObjectuiv(end_id, gl.GL_QUERY_RESULT_AVAILABLE):
                break
            start, end = c_uint64(), c_uint64()
            glGetQueryObjectui64v(start_id, gl.GL_QUERY_RESULT, byref(start))
            glGetQueryObjectui64v(end_id, gl.GL_QUERY_RESULT, byref(end))
            gl.glDeleteQueries(2, queries)
            self.pending.popleft()
            emit_detail_event(
                "preview_" + name + "_end", generation=generation, workflow="long_press_preview",
                duration_ms=max(0, end.value - start.value) / 1_000_000, **fields,
            )

    def release(self) -> None:
        self.poll()
        while self.pending:
            queries, *_ = self.pending.popleft()
            gl.glDeleteQueries(2, queries)
