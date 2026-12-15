"""Own long-press gesture generations; workers prepare, Qt only presents."""

from __future__ import annotations

from functools import partial
from pathlib import Path
import time
from typing import TYPE_CHECKING, Callable
from weakref import WeakMethod

from PySide6.QtCore import QMetaObject, QModelIndex, QPersistentModelIndex, QObject, QRect, Qt, QTimer, QUrl, Signal, Slot
from PySide6.QtGui import QImage, QPixmap

from ....application.ports import EditServicePort
from ....application.services.video_preparation_service import (
    PreparedVideo,
    ResolvedVideoSource,
    VideoPreparationRequest,
)
from ...detail_pipeline import AssetSourceIdentity, DetailRenderTransaction
from ...detail_render_coordinator import DetailRenderCoordinator
from ...preview_policy import speculative_media_enabled, windows_early_source_enabled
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
        video_preload=None,
    ) -> None:
        super().__init__(parent)
        self._preview_window = preview_window
        self._preview_window_provider = preview_window_provider
        self._edit_service_getter = edit_service_getter  # retained constructor compatibility
        self._session_getter = session_getter
        self._library_epoch_getter = library_epoch_getter
        self._scheduler = scheduler or PreviewPreparationScheduler(self)
        self._video_preload = video_preload
        self._retiring_player = None
        self._scheduler.ready.connect(self._prepared_ready)
        self._scheduler.failed.connect(self._preparation_failed)
        self._scheduler.source_resolved.connect(self._source_resolved)
        self._scheduler.verified.connect(self._verified_ready)
        self.transactions = DetailRenderCoordinator(self)
        self._generation = 0
        self._token: PreviewToken | None = None
        self._request: VideoPreparationRequest | None = None
        self._prepared: PreparedVideo | None = None
        self._early_source: ResolvedVideoSource | None = None
        self._early_loaded = False
        self._awaiting_verification: PreparedVideo | None = None
        self._preparation_error = None
        self._session = None
        self._triggered = False
        self._released = False
        self._lease = None
        self._window_bound = False
        self._closed = False
        self._active = False
        self._window_generation = None
        self._media_prepared_generation = None
        self._anchor = None
        self._thumbnail = None
        self._pressed_index = None
        self._pressed_view = None
        self._model_connections: tuple[QMetaObject.Connection, ...] = ()

    def bind_view(self, view: AssetGrid) -> None:
        view.previewProbeRequested.connect(partial(self._prepare_press, view))
        view.previewClickPending.connect(self._before_click)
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

    @staticmethod
    def _indexed_video_aspect(request: VideoPreparationRequest | None) -> float | None:
        # Live Photo rows describe the still image. The worker resolves motion geometry.
        if request is None or request.is_live:
            return None
        width, height = request.info.get("w"), request.info.get("h")
        rotation = request.info.get("video_rotation_cw")
        if (
            not isinstance(width, int) or width <= 0
            or not isinstance(height, int) or height <= 0
            or rotation not in (0, 90, 180, 270)
        ):
            return None
        return height / width if rotation in (90, 270) else width / height

    def _prepare_press(self, view: AssetGrid, index: QModelIndex) -> None:
        request = self._descriptor(index)
        if request is None or self._closed:
            return
        if self._token is not None:
            self.close_preview(False)
        self._generation += 1
        self._request = request
        self._pressed_index = QPersistentModelIndex(index)
        self._pressed_view = view
        model = index.model()
        self._model_connections = (
            model.dataChanged.connect(self._source_changed),
            model.rowsRemoved.connect(self._revalidate_pressed_source),
            model.layoutChanged.connect(self._revalidate_pressed_source),
        )
        self._token = PreviewToken(self._library_epoch_getter(), self._generation, request.asset_id)
        self._session = self._session_getter() if self._session_getter else None
        self._prepared = None
        self._early_source = self._awaiting_verification = None
        self._early_loaded = False
        self._preparation_error = None
        self._triggered = self._released = False
        self._window_generation = self._media_prepared_generation = None
        rect = view.visualRect(index)
        self._anchor = QRect(view.viewport().mapToGlobal(rect.topLeft()), rect.size())
        self._thumbnail = self._cached_thumbnail(index)

        self.transactions.begin(DetailRenderTransaction(
            generation=self._generation, asset_id=request.asset_id,
            media_kind="live_motion" if request.is_live else "video",
            source_identity=AssetSourceIdentity.from_info(
                request.media_path or request.adjustment_path, request.info),
            workflow="long_press_preview",
        ))
        self.transactions.mark_routed(self._generation, row=index.row())
        self.transactions.mark_preparing(self._generation)
        preview_event("press", self._generation)
        if self._video_preload is not None:
            self._video_preload.press(request)
        if self._session is not None:
            self._scheduler.request(
                self._token, request, self._session.media_preparation, foreground=False,
                early_source=windows_early_source_enabled(),
            )

    @staticmethod
    def _cached_thumbnail(index: QModelIndex) -> QPixmap | None:
        source = map_to_root_source(index)
        peek = getattr(source.model(), "full_thumbnail", None)
        if callable(peek):
            candidate = peek(source.row(), "gallery")
            if isinstance(candidate, QPixmap):
                return candidate
        snapshot = getattr(source.model(), "tile_snapshot", None)
        if callable(snapshot):
            tile = snapshot(source.row(), "gallery")
            pixmap = getattr(tile, "full_pixmap", None)
            if isinstance(pixmap, QPixmap):
                return pixmap
            image = getattr(tile, "micro_image", None)
            if isinstance(image, QImage) and not image.isNull():
                return QPixmap.fromImage(image)
        return None

    @Slot(QModelIndex)
    def _before_click(self, index: QModelIndex) -> None:
        # Clearing a loading URL can join Qt's loader inside mouseReleaseEvent,
        # delaying itemClicked. Retire delivery now and clear the URL once idle.
        if (
            self._retiring_player is not None or self._triggered or self._token is None
            or self._window_generation != self._generation or index != self._pressed_index
        ):
            return
        player = self._preview_window.take_loading_player(self)
        if player is not None:
            self._retiring_player = (player, self._generation)
            player.mediaStatusChanged.connect(self._loader_finished, Qt.ConnectionType.QueuedConnection)
            player.errorOccurred.connect(self._loader_finished, Qt.ConnectionType.QueuedConnection)

    @Slot()
    def _loader_finished(self) -> None:
        if self._retiring_player is not None and self.sender() is self._retiring_player[0]:
            self.drain_retired_player()

    @Slot()
    def drain_retired_player(self) -> None:
        retiring, self._retiring_player = self._retiring_player, None
        if retiring is not None:
            player, generation = retiring
            started = time.perf_counter()
            player.setSource(QUrl())
            player.deleteLater()
            preview_event("source_clear", generation,
                          duration_ms=(time.perf_counter() - started) * 1000)

    def _cancel_preparation(self) -> None:
        if self._token is not None and not self._triggered:
            preview_event("cancellation", self._generation, reason="speculative_gesture")
        self._scheduler.cancel()
        self._released = True
        if not self._triggered:
            generation = self._generation
            if self._preview_window is not None and self._window_generation == generation:
                self._preview_window.close_preview(False)
            self._window_closed(generation)

    def _is_current(self, token: PreviewToken) -> bool:
        return bool(
            not self._closed
            and not self._released
            and token == self._token
            and token.library_epoch == self._library_epoch_getter()
            and (self._session_getter is None or self._session_getter() is self._session)
            and self._pressed_source_matches()
        )

    def _pressed_source_matches(self) -> bool:
        index = self._pressed_index
        return bool(
            index is not None
            and index.isValid()
            and self._descriptor(QModelIndex(index)) == self._request
        )

    @Slot()
    def _revalidate_pressed_source(self) -> None:
        if self._token is not None and not self._pressed_source_matches():
            self._pressed_view.clear_press()
            self.cancel_preview()

    @Slot(QModelIndex, QModelIndex, "QList<int>")
    def _source_changed(self, first, last, _roles=None) -> None:
        index = self._pressed_index
        if index is not None and first.row() <= index.row() <= last.row():
            self._revalidate_pressed_source()

    def _handle_request_preview(self, view: AssetGrid, index: QModelIndex) -> None:
        started = time.perf_counter()
        # A timeout can only confirm the original press, never create a new one
        # from a row that was republished while the button was down.
        token = self._token
        if token is None or self._triggered or view is not self._pressed_view or index != self._pressed_index:
            return
        if not self._is_current(token):
            view.clear_press()
            self.cancel_preview()
            return
        self._triggered = True
        self._scheduler.promote(token)
        preview_event("trigger", token.request_generation)
        window = self._begin_window_request()
        if self._thumbnail is None:
            self._thumbnail = self._cached_thumbnail(index)
            if self._thumbnail is not None:
                window.update_thumbnail(self._thumbnail, token.request_generation)
        if self._session is not None:
            self._lease = self._session.foreground_activity.acquire()
        self._set_active(True)
        window.activate_preview(token.request_generation)
        if self._prepared is not None:
            prepared = self._prepared
            if self._video_preload is not None and self._video_preload.waiting_for_gesture(prepared):
                # Let the thumbnail feedback paint before binding the player.
                def adopt():
                    if self._is_current(token) and self._prepared is prepared:
                        self._present(prepared)

                QTimer.singleShot(0, self, adopt)
            else:
                self._present(prepared)
        elif self._preparation_error is not None:
            self._preparation_failed(token, self._preparation_error)
        elif self._session is None:
            self._preparation_failed(token, RuntimeError("No active library session"))
        preview_event(
            "gui_prepare",
            token.request_generation,
            duration_ms=(time.perf_counter() - started) * 1000,
        )

    def _source_resolved(self, token: PreviewToken, source: ResolvedVideoSource) -> None:
        if self._retiring_player is not None and not self._triggered:
            return
        if not self._is_current(token) or self._early_source is not None or self._prepared is not None:
            return
        if source.asset_id != token.asset_id or source.adjustment_path != self._request.adjustment_path:
            return
        window = self._begin_window_request()
        if self._video_preload is not None and self._video_preload.waiting_for_gesture(source):
            # Prepare only the hidden placeholder. A short click still owns the source.
            return
        self._early_source = source
        if not window.open_preview_source(source, token.request_generation):
            self._early_source = None

    def _source_loaded(self, generation: int) -> None:
        token = self._token
        if (token is not None and token.request_generation == generation
                and self._early_source is not None and self._is_current(token)):
            self._early_loaded = True
            self._verify_open_source(token)

    def _verify_open_source(self, token: PreviewToken) -> None:
        if self._early_loaded and self._awaiting_verification is not None:
            prepared, self._awaiting_verification = self._awaiting_verification, None
            self._scheduler.verify(
                token, self._request, self._session.media_preparation, prepared, foreground=self._triggered,
            )

    def _prepared_ready(self, token: PreviewToken, prepared: PreparedVideo) -> None:
        if not self._is_current(token):
            return
        source = self._early_source
        if source is not None:
            if source.media_path != prepared.media_path or source.revision != prepared.source_revision:
                self._preparation_failed(token, OSError("Video source changed while opening"))
                return
            self._awaiting_verification = prepared
            self._verify_open_source(token)
            return
        self._verified_ready(token, prepared)

    def _verified_ready(self, token: PreviewToken, prepared: PreparedVideo) -> None:
        if not self._is_current(token):
            return
        if (self._media_prepared_generation == token.request_generation and self._preview_window is not None
                and self._preview_window.resume_verified_retry(token.request_generation, prepared)):
            return
        self._prepared = prepared
        if (not self._triggered and self._video_preload is not None
                and self._video_preload.waiting_for_gesture(prepared)):
            return
        if self._triggered or (speculative_media_enabled() and self._retiring_player is None):
            self._present(prepared)

    def _present(self, prepared: PreparedVideo) -> None:
        token = self._token
        if (token is None or not self._is_current(token)
                or self._media_prepared_generation == token.request_generation):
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
        window = self._begin_window_request()
        self._media_prepared_generation = token.request_generation
        if speculative_media_enabled():
            options = {"video_preload": self._video_preload} if self._video_preload is not None else {}
            window.prepare_preview(prepared, transaction, **options)
        else:
            window.show_prepared(prepared, transaction)

    def _begin_window_request(self):
        window = self._resolve_preview_window()
        if self._window_generation != self._generation:
            self._window_generation = self._generation
            validate = WeakMethod(self._window_request_is_current)

            def request_is_current(generation: int) -> bool:
                check = validate()
                return check is not None and check(generation)

            window.show_placeholder(
                self._thumbnail, self._anchor,
                request_generation=self._generation, defer_show=True,
                aspect_ratio_hint=self._indexed_video_aspect(self._request),
                request_is_current=request_is_current,
            )
        return window

    def _window_request_is_current(self, generation: int) -> bool:
        token = self._token
        return token is not None and token.request_generation == generation and self._is_current(token)

    def _preparation_failed(self, token, error) -> None:
        if not self._is_current(token):
            return
        if not self._triggered:
            self._prepared = None
            self._preparation_error = error
            if self._early_source is not None:
                self._preview_window.show_unavailable()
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
            if hasattr(self._preview_window, "previewSourceLoaded"):
                self._preview_window.previewSourceLoaded.connect(self._source_loaded)
            if hasattr(self._preview_window, "previewRetryNeedsVerification"):
                self._preview_window.previewRetryNeedsVerification.connect(self._verify_retry_source)
            self._preview_window.previewUnavailable.connect(self.previewUnavailable.emit)
            self._preview_window.playbackUnavailable.connect(self._playback_failed)
            self._window_bound = True
        return self._preview_window

    def _verify_retry_source(self, generation: int) -> None:
        token = self._token
        if (token is not None and generation == token.request_generation
                and self._prepared is not None and self._is_current(token)):
            self._scheduler.verify(
                token, self._request, self._session.media_preparation, self._prepared, foreground=self._triggered,
            )

    def _window_destroyed(self, *_args) -> None:
        self._scheduler.cancel()
        self._preview_window = None
        self._window_bound = False
        self._window_closed(self._generation)

    def _media_presented(self, generation: int) -> None:
        token = self._token
        if token is None or generation != token.request_generation or not self._is_current(token):
            return
        kind = "live_motion_frame" if self._request.is_live else "video_frame"
        self.transactions.mark_surface_presented(generation, kind)

    def _playback_failed(self, generation: int) -> None:
        if self._token is not None and generation == self._token.request_generation:
            self._scheduler.cancel()
            if not self._triggered:
                self._prepared = self._awaiting_verification = None
                return
            self._released = True
            preview_event("playback_unavailable", generation)
            self.transactions.mark_failed(generation, message="preview_playback_unavailable")
            self._release_activity()

    def close_preview(self, delayed: bool = True) -> None:
        self._scheduler.cancel()
        self._released = True
        delayed = bool(delayed and self._triggered)
        if self._preview_window is not None:
            self._preview_window.close_preview(delayed)
        if not delayed:
            self._window_closed(self._generation)

    def close_preview_after_release(self) -> None:
        preview_event("release", self._generation)
        self.close_preview(True)

    def cancel_preview(self) -> None:
        if self._video_preload is not None:
            self._video_preload.cancel_gesture()
        if self._token is not None:
            preview_event("cancellation", self._generation, reason="view_or_session")
        self.close_preview(False)

    def _window_closed(self, generation: int) -> None:
        if (generation != self._generation or
                (self._token is None and self._lease is None and not self._active)):
            return
        self.transactions.cancel_current()
        for connection in self._model_connections:
            QObject.disconnect(connection)
        self._model_connections = ()
        self._token = None
        self._prepared = None
        self._early_source = self._awaiting_verification = None
        self._early_loaded = False
        self._pressed_index = None
        self._pressed_view = None
        self._triggered = False
        self._release_activity()
        preview_event("resources_released", generation)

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
        if self._closed:
            return
        self._closed = True
        self.cancel_preview()
        self.drain_retired_player()
        self._scheduler.shutdown()
        if self._preview_window is not None:
            if self._window_bound:
                # The view can release the last controller reference while Qt
                # is destroying its signal connections. Avoid re-entering it.
                self._preview_window.destroyed.disconnect(self._window_destroyed)
            self._preview_window.shutdown_threaded_playback()
