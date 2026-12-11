"""Prepare the Windows preview shader in an isolated OpenGL process."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from time import perf_counter

from PySide6.QtCore import QCoreApplication, QEvent, QObject, QProcess, QStandardPaths, QTimer, Qt
from PySide6.QtGui import QGuiApplication, QOffscreenSurface, QOpenGLContext, QSurfaceFormat

from .preview_policy import cached_programs_enabled
from .preview_preparation import preview_event
from .render_backend import desktop_opengl_surface_format, selected_rhi_backend_name
from .shader_data import ADJUSTED_OPENGL_SHADER_FILES, program_shader_source, shader_bytes, shader_resource_path


_QUIET_MS = 500
_COMPILE_TIMEOUT_MS = 10_000
_INPUT_EVENTS = frozenset({
    QEvent.Type.MouseMove, QEvent.Type.MouseButtonPress, QEvent.Type.MouseButtonRelease,
    QEvent.Type.Wheel, QEvent.Type.KeyPress, QEvent.Type.TouchBegin,
    QEvent.Type.TouchUpdate, QEvent.Type.TouchEnd, QEvent.Type.NativeGesture,
    QEvent.Type.ApplicationStateChange,
})


def shader_warmup_enabled() -> bool:
    return (
        sys.platform == "win32"
        and QGuiApplication.platformName() == "windows"
        and selected_rhi_backend_name() == "opengl"
        and os.environ.get("IPHOTO_PREVIEW_BACKEND", "auto").lower() != "raster"
        and os.environ.get("IPHOTO_WINDOWS_PREVIEW_SHADER_WARMUP", "1") != "0"
        and os.environ.get("IPHOTO_DISABLE_OPENGL", "").strip().lower() not in {"1", "true", "yes", "on"}
        and cached_programs_enabled()
        and _program_cache_enabled()
    )


def _program_cache_enabled() -> bool:
    try:
        disabled = int(os.environ.get("QT_DISABLE_SHADER_DISK_CACHE", "0")) != 0
    except ValueError:
        disabled = False
    return not disabled and not QCoreApplication.testAttribute(Qt.ApplicationAttribute.AA_DisableShaderDiskCache)


class PreviewShaderWarmup(QObject):
    """Launch at most one shader helper after Gallery is ready and input settles."""

    def __init__(self, app, window, gallery, *, packaged: bool) -> None:
        super().__init__(app)
        self._app = app
        self._window = window
        self._gallery = gallery
        self._packaged = packaged
        self._process: QProcess | None = None
        self._started_at = 0.0
        self._timed_out = False
        self._shutting_down = False
        self._quiet = QTimer(self)
        self._quiet.setSingleShot(True)
        self._quiet.setInterval(_QUIET_MS)
        self._quiet.timeout.connect(self._start)
        self._timeout = QTimer(self)
        self._timeout.setSingleShot(True)
        self._timeout.setInterval(_COMPILE_TIMEOUT_MS)
        self._timeout.timeout.connect(self._expire)
        app.installEventFilter(self)
        self._quiet.start()

    def eventFilter(self, watched, event):  # type: ignore[override]
        if (event.type() in _INPUT_EVENTS or (watched is self._gallery and event.type() == QEvent.Type.Show)
                or (watched is self._window and event.type() == QEvent.Type.WindowActivate)):
            self._quiet.start()
        return super().eventFilter(watched, event)

    def _start(self) -> None:
        if (not self._gallery.isVisible() or not self._window.isActiveWindow()
                or self._app.mouseButtons() != Qt.MouseButton.NoButton):
            # The next activation or input event will rearm the quiet period.
            return
        self._app.removeEventFilter(self)
        screen = self._window.screen()
        program = sys.executable
        args = ["--preview-shader-warmup", json.dumps({
            "application": self._app.applicationName(),
            "organization": self._app.organizationName(),
            "domain": self._app.organizationDomain(),
            "screen": screen.name() if screen is not None else "",
            "test_mode": QStandardPaths.isTestModeEnabled(),
        })]
        if self._packaged:
            program = QCoreApplication.applicationFilePath() or program
        else:
            entrypoint = Path(__file__).parents[2] / "entrypoint.py"
            args[:0] = [str(entrypoint)] if entrypoint.is_file() else ["-m", "iPhoto.entrypoint"]
        process = QProcess(self)
        process.finished.connect(self._finished)
        process.errorOccurred.connect(self._process_error)
        self._process = process
        self._started_at = perf_counter()
        preview_event("shader_warmup_start", 0)
        self._timeout.start()
        # PySide's link() can hold the GIL during a cold driver compile.
        process.start(program, args)

    def _expire(self) -> None:
        if self._process is not None:
            self._timed_out = True
            self._process.kill()

    def _process_error(self, error: QProcess.ProcessError) -> None:
        if error == QProcess.ProcessError.FailedToStart:
            self._finish("start_failed")

    def _finished(self, exit_code: int, exit_status: QProcess.ExitStatus) -> None:
        if self._shutting_down:
            result = "cancelled"
        elif self._timed_out:
            result = "timeout"
        elif exit_status != QProcess.ExitStatus.NormalExit:
            result = "crashed"
        else:
            result = {0: "linked", 2: "unsupported"}.get(exit_code, "failed")
        self._finish(result)

    def _finish(self, result: str) -> None:
        self._timeout.stop()
        process, self._process = self._process, None
        if process is not None:
            try:
                link_ms = float(bytes(process.readAllStandardOutput()).strip())
            except ValueError:
                link_ms = None
            preview_event("shader_warmup_end", 0, result=result, link_ms=link_ms,
                          duration_ms=(perf_counter() - self._started_at) * 1000)
            process.deleteLater()

    def shutdown(self) -> None:
        self._shutting_down = True
        self._quiet.stop()
        self._timeout.stop()
        self._app.removeEventFilter(self)
        process = self._process
        if process is not None and process.state() != QProcess.ProcessState.NotRunning:
            process.kill()
            process.waitForFinished(250)


def run_shader_warmup(arguments: list[str]) -> int:
    if sys.platform != "win32" or len(arguments) != 1 or not _program_cache_enabled():
        return 2
    try:
        options = json.loads(arguments[0])
        QStandardPaths.setTestModeEnabled(bool(options["test_mode"]))
        QGuiApplication.setAttribute(Qt.ApplicationAttribute.AA_UseDesktopOpenGL)
        QSurfaceFormat.setDefaultFormat(desktop_opengl_surface_format())
        app = QGuiApplication(["iPhoto", "-platform", "windows"])
        app.setApplicationName(options["application"])
        app.setOrganizationName(options["organization"])
        app.setOrganizationDomain(options["domain"])
        if not _program_cache_enabled():
            return 2
        screen = next((s for s in app.screens() if s.name() == options["screen"]), app.primaryScreen())
        context = QOpenGLContext()
        context.setScreen(screen)
        context.setFormat(QSurfaceFormat.defaultFormat())
        if not context.create():
            return 2
        surface = QOffscreenSurface(screen)
        surface.setFormat(context.format())
        surface.create()
        if not surface.isValid() or not context.makeCurrent(surface):
            return 2
        try:
            return _compile_adjusted_preview(context)
        finally:
            context.doneCurrent()
            surface.destroy()
    except Exception:  # noqa: BLE001 - optional helper, GUI still loads the shader normally
        return 1


def _compile_adjusted_preview(context: QOpenGLContext) -> int:
    from OpenGL import GL
    from PySide6.QtOpenGL import QOpenGLShader, QOpenGLShaderProgram

    if not context.hasExtension(b"GL_ARB_get_program_binary"):
        return 2
    renderer = (GL.glGetString(GL.GL_RENDERER) or b"").lower()
    if (not renderer or any(software in renderer for software in (b"llvmpipe", b"softpipe", b"gdi generic", b"software"))
            or not int(GL.glGetIntegerv(GL.GL_NUM_PROGRAM_BINARY_FORMATS))):
        return 2
    program = QOpenGLShaderProgram()
    for kind, filename in zip(
        (QOpenGLShader.ShaderTypeBit.Vertex, QOpenGLShader.ShaderTypeBit.Fragment),
        ADJUSTED_OPENGL_SHADER_FILES,
        strict=True,
    ):
        source = program_shader_source(shader_bytes(shader_resource_path(filename)).decode("utf-8"))
        if not program.addCacheableShaderFromSourceCode(kind, source):
            return 1
    started = perf_counter()
    if not program.link():
        return 1
    if sys.stdout is not None:
        print((perf_counter() - started) * 1000, flush=True)
    return 0
