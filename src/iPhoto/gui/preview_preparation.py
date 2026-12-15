"""Bounded Qt transport for library video preparation, with latest-request delivery."""

from __future__ import annotations

from dataclasses import dataclass, replace
from threading import Event
from typing import Any
import os
import sys
import time

from PySide6.QtCore import QObject, QRunnable, QThreadPool, Signal, Slot

from iPhoto.application.services.video_preparation_service import (
    PreparedVideo,
    VideoPreparationDeferred,
    VideoPreparationRequest,
)
from iPhoto.gui.detail_profile import emit_detail_event
from iPhoto.gui.video_open import failed_sources, fast_open_enabled


def preview_event(stage: str, generation: int, **details: Any) -> None:
    emit_detail_event(
        "preview_" + stage, generation=generation, workflow="long_press_preview", **details
    )


@dataclass(frozen=True, slots=True)
class PreviewToken:
    library_epoch: int
    request_generation: int
    asset_id: str


class _Signals(QObject):
    completed = Signal(object, object, object, bool)
    resolved = Signal(object, object)


class _Worker(QRunnable):
    def __init__(self, token, request, service, signals, *, early_source, verify) -> None:
        super().__init__()
        if verify is None and not request.is_live and fast_open_enabled(request.media_path, preview=True):
            request = replace(request, try_fast_open=True, fast_open_exclusions=failed_sources())
        self.token, self.request, self.service, self.signals = token, request, service, signals
        self.cancelled = Event()
        self.early_source, self.verify = early_source, verify

    def run(self) -> None:
        result = error = None
        started = time.perf_counter()
        generation = self.token.request_generation
        try:
            if self.verify is not None:
                self.service.verify_source(self.request, self.verify, cancelled=self.cancelled.is_set)
                result = self.verify
                preview_event("source_verify_end", generation, duration_ms=(time.perf_counter() - started) * 1000)
            else:
                request = self.request
                options = {"cancelled": self.cancelled.is_set}
                if self.early_source:
                    if os.environ.get("IPHOTO_WINDOWS_PREVIEW_LIMITED_PROBE") == "1":
                        request = replace(request, try_limited_preview_probe=True)
                    def resolved(source):
                        preview_event("source_resolve_end", generation, duration_ms=(time.perf_counter() - started) * 1000)
                        self.signals.resolved.emit(self.token, source)

                    options["on_source_resolved"] = resolved
                result = self.service.prepare(request, **options)
                self._warm_shaders(result)
        except Exception as exc:  # noqa: BLE001 - async preparation boundary
            error = exc
        try:
            self.signals.completed.emit(self.token, result, error, self.verify is not None)
        except RuntimeError:
            pass  # The application may already have destroyed its Qt transport.

    def _warm_shaders(self, result) -> None:
        if (
            isinstance(result, PreparedVideo) and not self.cancelled.is_set()
            and os.environ.get("IPHOTO_PREVIEW_BACKEND", "auto").lower() != "raster"
        ):
            from .render_backend import selected_rhi_backend_name
            from .shader_data import warm_preview_shaders

            try:
                warm_preview_shaders(
                    adjusted=result.adjusted_preview or sys.platform == "darwin",
                    backend=selected_rhi_backend_name(),
                )
            except OSError:
                preview_event("shader_warmup_failed", self.token.request_generation)


class PreviewPreparationScheduler(QObject):
    source_resolved = Signal(object, object)
    ready = Signal(object, object)
    verified = Signal(object, object)
    failed = Signal(object, object)

    def __init__(self, parent=None, *, workers: int = 2) -> None:
        super().__init__(parent)
        self._pool = QThreadPool(self)
        self._pool.setMaxThreadCount(max(1, min(2, workers)))
        self._signals = _Signals(self)
        self._signals.completed.connect(self._completed)
        self._signals.resolved.connect(self._resolved)
        self._running: dict[PreviewToken, _Worker] = {}
        self._pending = None
        self._current: PreviewToken | None = None
        self._confirmed = False
        self._closed = False

    def request(
        self,
        token: PreviewToken,
        request: VideoPreparationRequest,
        service,
        *,
        foreground: bool = True,
        early_source: bool = False,
    ) -> None:
        if self._closed:
            return
        if token == self._current and (token in self._running or self._pending is not None):
            return
        self.cancel()
        self._current = token
        self._confirmed = foreground
        self._pending = (token, request, service, early_source, None, foreground)
        self._drain()

    def verify(self, token: PreviewToken, request: VideoPreparationRequest, service, prepared, *, foreground: bool) -> None:
        if self._closed or token != self._current or token in self._running or self._pending is not None:
            return
        self._pending = (token, request, service, False, prepared, foreground)
        self._drain()

    def promote(self, token: PreviewToken) -> None:
        if token != self._current or self._closed:
            return
        self._confirmed = True
        if self._pending is not None:
            self._pending = (*self._pending[:-1], True)
            preview_event("preparation_promoted", token.request_generation)
            self._drain()

    def cancel(self) -> None:
        self._current = None
        self._confirmed = False
        self._pending = None
        for worker in self._running.values():
            worker.cancelled.set()

    def shutdown(self) -> None:
        self._closed = True
        self.cancel()

    def _drain(self) -> None:
        if (
            self._closed
            or self._pending is None
            or len(self._running) >= self._pool.maxThreadCount()
        ):
            return
        token, request, service, early_source, verify, foreground = self._pending
        # A mouse press may use one lane. The other remains available when
        # the hold threshold promotes the current request to foreground.
        if not foreground and self._running:
            return
        self._pending = None
        if verify is None:
            request = replace(request, speculative=not foreground)
        worker = _Worker(token, request, service, self._signals, early_source=early_source, verify=verify)
        self._running[token] = worker
        if verify is None:
            preview_event("preparation_started", token.request_generation)
        self._pool.start(worker)

    @Slot(object, object)
    def _resolved(self, token, source) -> None:
        if not self._closed and token == self._current:
            self.source_resolved.emit(token, source)

    @Slot(object, object, object, bool)
    def _completed(self, token, result, error, verification: bool) -> None:
        worker = self._running.pop(token, None)
        if not self._closed and token == self._current:
            if isinstance(error, VideoPreparationDeferred) and worker is not None and worker.request.speculative:
                # Promotion can precede this queued completion. In either
                # order, only a confirmed hold may restart the worker.
                self._pending = (token, worker.request, worker.service, worker.early_source, None, self._confirmed)
                if not self._confirmed:
                    return
            elif error is None:
                if verification:
                    self.verified.emit(token, result)
                else:
                    preview_event("preparation_ready", token.request_generation)
                    self.ready.emit(token, result)
            elif not isinstance(error, InterruptedError):
                self.failed.emit(token, error)
        else:
            preview_event("preparation_discarded", token.request_generation)
        self._drain()
