"""Bounded Qt transport for library video preparation, with latest-request delivery."""

from __future__ import annotations

from dataclasses import dataclass, replace
from threading import Event
from typing import Any
import os
import sys

from PySide6.QtCore import QObject, QRunnable, QThreadPool, Signal, Slot

from iPhoto.application.services.video_preparation_service import (
    PreparedVideo,
    VideoPreparationRequest,
)
from iPhoto.gui.detail_profile import emit_detail_event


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
    completed = Signal(object, object, object)


class _Worker(QRunnable):
    def __init__(self, token, request, service, signals) -> None:
        super().__init__()
        self.token, self.request, self.service, self.signals = token, request, service, signals
        self.cancelled = Event()

    def run(self) -> None:
        result = error = None
        try:
            request = self.request
            if sys.platform == "win32" and isinstance(request, VideoPreparationRequest):
                request = replace(request, prefer_preview_header=True)
            result = self.service.prepare(request, cancelled=self.cancelled.is_set)
            if (
                isinstance(result, PreparedVideo)
                and not self.cancelled.is_set()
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
                    # Missing optional GPU resources still follow the popup's
                    # controlled initialization failure/compatibility path.
                    preview_event("shader_warmup_failed", self.token.request_generation)
        except Exception as exc:  # noqa: BLE001 - async preparation boundary
            error = exc
        try:
            self.signals.completed.emit(self.token, result, error)
        except RuntimeError:
            pass  # The application may already have destroyed its Qt transport.


class PreviewPreparationScheduler(QObject):
    ready = Signal(object, object)
    failed = Signal(object, object)

    def __init__(self, parent=None, *, workers: int = 2) -> None:
        super().__init__(parent)
        self._pool = QThreadPool(self)
        self._pool.setMaxThreadCount(max(1, min(2, workers)))
        self._signals = _Signals(self)
        self._signals.completed.connect(self._completed)
        self._running: dict[PreviewToken, _Worker] = {}
        self._pending = None
        self._current: PreviewToken | None = None
        self._closed = False

    def request(
        self,
        token: PreviewToken,
        request: VideoPreparationRequest,
        service,
        *,
        foreground: bool = True,
    ) -> None:
        if self._closed:
            return
        if token == self._current and (token in self._running or self._pending is not None):
            return
        self.cancel()
        self._current = token
        self._pending = (token, request, service, foreground)
        self._drain()

    def promote(self, token: PreviewToken) -> None:
        if token != self._current or self._closed:
            return
        if self._pending is not None:
            self._pending = (*self._pending[:3], True)
            preview_event("preparation_promoted", token.request_generation)
            self._drain()

    def cancel(self) -> None:
        self._current = None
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
        token, request, service, foreground = self._pending
        # A mouse press may use one lane. The other remains available when
        # the hold threshold promotes the current request to foreground.
        if not foreground and self._running:
            return
        self._pending = None
        worker = _Worker(token, request, service, self._signals)
        self._running[token] = worker
        preview_event("preparation_started", token.request_generation)
        self._pool.start(worker)

    @Slot(object, object, object)
    def _completed(self, token, result, error) -> None:
        self._running.pop(token, None)
        if not self._closed and token == self._current:
            if error is None:
                preview_event("preparation_ready", token.request_generation)
                self.ready.emit(token, result)
            elif not isinstance(error, InterruptedError):
                self.failed.emit(token, error)
        else:
            preview_event("preparation_discarded", token.request_generation)
        self._drain()
