"""Own long-press gesture generations; workers prepare, Qt only presents."""

from __future__ import annotations

from functools import partial
from pathlib import Path
import time
from typing import TYPE_CHECKING, Callable

from PySide6.QtCore import QModelIndex, QObject, QRect, Signal
from PySide6.QtGui import QPixmap

from ....application.ports import EditServicePort
from ....application.services.video_preparation_service import (
    PreparedVideo,
    VideoPreparationRequest,
)
from ...detail_pipeline import AssetSourceIdentity, DetailRenderTransaction
from ...detail_render_coordinator import DetailRenderCoordinator
from ...preview_preparation import PreviewPreparationScheduler, PreviewToken, preview_event
from ..models.proxy_mapping import map_to_root_source
from ..models.roles import Roles
from ..widgets.asset_grid import AssetGrid

if TYPE_CHECKING:
    from ..widgets.preview_window import PreviewWindow


class PreviewController(QObject):
    previewActiveChanged = Signal(bool)
    previewUnavailable = Signal(str)

    def __init__(
        self,
        preview_window: PreviewWindow | None = None,
        edit_service_getter: Callable[[], EditServicePort | None] | None = None,
        parent: QObject | None = None,
        *,
        preview_window_provider: Callable[[], PreviewWindow] | None = None,
        session_getter: Callable | None = None,
        library_epoch_getter: Callable[[], int] = lambda: 0,
        scheduler: PreviewPreparationScheduler | None = None,
    ) -> None:
        super().__init__(parent)
        self._preview_window = preview_window
        self._preview_window_provider = preview_window_provider
        self._edit_service_getter = edit_service_getter  # retained constructor compatibility
        self._session_getter = session_getter
        self._library_epoch_getter = library_epoch_getter
        self._scheduler = scheduler or PreviewPreparationScheduler(self)
        self._scheduler.ready.connect(self._prepared_ready)
        self._scheduler.failed.connect(self._preparation_failed)
        self.transactions = DetailRenderCoordinator(self)
        self._generation = 0
        self._token: PreviewToken | None = None
        self._request: VideoPreparationRequest | None = None
        self._prepared: PreparedVideo | None = None
        self._preparation_error = None
        self._session = None
        self._triggered = False
        self._released = False
        self._lease = None
        self._window_bound = False
        self._closed = False
        self._active = False

    def bind_view(self, view: AssetGrid) -> None:
        view.previewProbeRequested.connect(partial(self._prepare_press, view))
        view.previewPreparationCancelled.connect(self._cancel_preparation)
        view.requestPreview.connect(partial(self._handle_request_preview, view))
        view.previewReleased.connect(self.close_preview_after_release)
        view.previewCancelled.connect(self.cancel_preview)
        view.modelAboutToChange.connect(lambda _model: self.cancel_preview())
        view.viewportVisibilityChanged.connect(
            lambda shown: None if shown else self.cancel_preview()
        )

    @staticmethod
    def _descriptor(index: QModelIndex) -> VideoPreparationRequest | None:
        if not index or not index.isValid():
            return None
        source = map_to_root_source(index)
        model = source.model()
        describe = getattr(model, "preview_descriptor", None)
        if callable(describe):
            value = describe(source.row())
            return value if isinstance(value, VideoPreparationRequest) else None
        # Compatibility models may expose in-memory roles. In particular never
        # ask LIVE_MOTION_ABS: its legacy implementation can synchronously query SQL.
        is_live, is_video = bool(index.data(Roles.IS_LIVE)), bool(index.data(Roles.IS_VIDEO))
        raw = index.data(Roles.ABS)
        if not raw or not (is_live or is_video):
            return None
        info = index.data(Roles.INFO)
        info = info if isinstance(info, dict) else {}
        return VideoPreparationRequest(
            str(index.data(Roles.ASSET_ID) or raw),
            Path(str(raw)),
            None if is_live else Path(str(raw)),
            is_live,
            info,
        )

    def _prepare_press(self, view: AssetGrid, index: QModelIndex) -> None:
        del view
        request = self._descriptor(index)
        if request is None or self._closed:
            return
        self.close_preview(False)
        self._generation += 1
        self._request = request
        self._token = PreviewToken(self._library_epoch_getter(), self._generation, request.asset_id)
        self._session = self._session_getter() if self._session_getter else None
        self._prepared = None
        self._preparation_error = None
        self._triggered = self._released = False
        preview_event("press", self._generation)
        if self._session is not None:
            self._scheduler.request(self._token, request, self._session.media_preparation, foreground=False)

    def _cancel_preparation(self) -> None:
        self._scheduler.cancel()
        self._released = True
        if not self._triggered:
            self._token = None
            self._prepared = None

    def _is_current(self, token: PreviewToken) -> bool:
        return bool(
            not self._closed
            and not self._released
            and token == self._token
            and token.library_epoch == self._library_epoch_getter()
            and (self._session_getter is None or self._session_getter() is self._session)
        )

    def _handle_request_preview(self, view: AssetGrid, index: QModelIndex) -> None:
        started = time.perf_counter()
        descriptor = self._descriptor(index)
        if descriptor is None:
            return
        if self._request != descriptor or self._token is None:
            self._prepare_press(view, index)
        token = self._token
        if token is None or not self._is_current(token):
            return
        self._triggered = True
        self._scheduler.promote(token)
        preview_event("trigger", token.request_generation)
        rect = view.visualRect(index)
        anchor = QRect(view.viewport().mapToGlobal(rect.topLeft()), rect.size())
        window = self._resolve_preview_window()
        thumbnail = None
        source = map_to_root_source(index)
        peek = getattr(source.model(), "full_thumbnail", None)
        if callable(peek):
            candidate = peek(source.row(), "gallery")
            if isinstance(candidate, QPixmap):
                thumbnail = candidate
        identity = AssetSourceIdentity.from_info(
            descriptor.media_path or descriptor.adjustment_path,
            descriptor.info,
        )
        self.transactions.begin(
            DetailRenderTransaction(
                generation=token.request_generation,
                asset_id=descriptor.asset_id,
                media_kind="live_motion" if descriptor.is_live else "video",
                source_identity=identity,
                workflow="long_press_preview",
            )
        )
        self.transactions.mark_routed(token.request_generation, row=index.row())
        self.transactions.mark_preparing(token.request_generation)
        if self._session is not None:
            self._lease = self._session.foreground_activity.acquire()
        self._set_active(True)
        # Keep the Gallery thumbnail stable until metadata selects the popup.
        # Showing a separate placeholder tool first causes a second native leave
        # on macOS and cancels the existing single-popup long-press gesture.
        window.show_placeholder(
            thumbnail, anchor, request_generation=token.request_generation, defer_show=True
        )
        if self._prepared is not None:
            self._present(self._prepared)
        elif self._preparation_error is not None:
            self._preparation_failed(token, self._preparation_error)
        elif self._session is None:
            self._preparation_failed(token, RuntimeError("No active library session"))
        preview_event(
            "gui_prepare",
            token.request_generation,
            duration_ms=(time.perf_counter() - started) * 1000,
        )

    def _prepared_ready(self, token: PreviewToken, prepared: PreparedVideo) -> None:
        if not self._is_current(token):
            return
        self._prepared = prepared
        if self._triggered:
            self._present(prepared)

    def _present(self, prepared: PreparedVideo) -> None:
        token = self._token
        if token is None or not self._is_current(token):
            return
        # Replace the provisional identity with the actual MOV/file revision.
        transaction = DetailRenderTransaction(
            generation=token.request_generation,
            asset_id=prepared.asset_id,
            media_kind="live_motion" if self._request.is_live else "video",
            source_identity=AssetSourceIdentity.create(
                prepared.media_path,
                size_bytes=prepared.size_bytes,
                source_mtime_ns=prepared.mtime_ns,
                width=prepared.metadata.raw_width,
                height=prepared.metadata.raw_height,
            ),
            workflow="long_press_preview",
        )
        if not self.transactions.refine_prepared_transaction(transaction):
            return
        self._resolve_preview_window().show_prepared(prepared, transaction)

    def _preparation_failed(self, token, error) -> None:
        if not self._is_current(token):
            return
        if not self._triggered:
            self._prepared = None
            self._preparation_error = error
            return
        self.transactions.mark_failed(token.request_generation, message=type(error).__name__)
        self._resolve_preview_window().show_unavailable()
        self._release_activity()

    def _resolve_preview_window(self) -> PreviewWindow:
        if self._preview_window is None:
            if self._preview_window_provider is None:
                raise RuntimeError("Preview window provider is unavailable")
            self._preview_window = self._preview_window_provider()
        if not self._window_bound:
            self._preview_window.destroyed.connect(self._window_destroyed)
            self._preview_window.previewClosed.connect(self._window_closed)
            self._preview_window.mediaPresented.connect(self._media_presented)
            self._preview_window.previewUnavailable.connect(self.previewUnavailable.emit)
            self._preview_window.playbackUnavailable.connect(self._playback_failed)
            self._window_bound = True
        return self._preview_window

    def _window_destroyed(self, *_args) -> None:
        self._scheduler.cancel()
        self._preview_window = None
        self._window_bound = False
        self._window_closed(self._generation)

    def _media_presented(self, generation: int) -> None:
        if self._token is None or generation != self._token.request_generation:
            return
        kind = "live_motion_frame" if self._request.is_live else "video_frame"
        self.transactions.mark_surface_presented(generation, kind)

    def _playback_failed(self, generation: int) -> None:
        if self._token is not None and generation == self._token.request_generation:
            self._scheduler.cancel()
            self._released = True
            preview_event("playback_unavailable", generation)
            self.transactions.mark_failed(generation, message="preview_playback_unavailable")
            self._release_activity()

    def close_preview(self, delayed: bool = True) -> None:
        self._cancel_preparation()
        if self._preview_window is not None:
            self._preview_window.close_preview(delayed)
        if not delayed:
            self._window_closed(self._generation)

    def close_preview_after_release(self) -> None:
        self.close_preview(True)

    def cancel_preview(self) -> None:
        self.close_preview(False)

    def _window_closed(self, generation: int) -> None:
        if generation != self._generation:
            return
        self.transactions.cancel_current()
        self._token = None
        self._prepared = None
        self._triggered = False
        self._release_activity()

    def _release_activity(self) -> None:
        if self._lease is not None:
            self._lease.close()
            self._lease = None
        self._set_active(False)

    def _set_active(self, active: bool) -> None:
        if active != self._active:
            self._active = active
            self.previewActiveChanged.emit(active)

    def shutdown(self) -> None:
        self._closed = True
        self.cancel_preview()
        self._scheduler.shutdown()
