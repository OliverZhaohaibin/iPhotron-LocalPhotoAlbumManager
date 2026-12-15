"""One speculative Qt source for the Gallery gesture, never a second playback pipeline."""

from __future__ import annotations

from dataclasses import replace
import logging
import os
from threading import Event
import time

from PySide6.QtCore import QEvent, QModelIndex, QObject, QPersistentModelIndex, QThreadPool, QTimer, QUrl, Signal, Slot

from iPhoto.application.services.video_preparation_service import (
    PreparedVideo, ResolvedVideoSource, VideoPreparationRequest,
)
from .detail_profile import emit_detail_event
from .preview_policy import windows_early_source_enabled
from .ui.models.proxy_mapping import map_to_root_source
from .video_open import failed_sources, fast_open_enabled, probe_failures, probe_key, remember_probe_failure

_LOG = logging.getLogger(__name__)


def preload_enabled() -> bool:
    # Opt in until packaged latency and cancellation gates have passed.
    return (
        os.environ.get("IPHOTO_WINDOWS_VIDEO_PRELOAD") == "1"
        and os.environ.get("IPHOTO_VIDEO_FAST_OPEN", "1") != "0"
        and os.environ.get("QT_MEDIA_BACKEND", "").strip().lower() in {"", "ffmpeg"}
        and windows_early_source_enabled()
    )


class PreloadedVideo(QObject):
    """Keep the original sink attached while ownership passes to a VideoArea."""

    verified = Signal(bool)

    def __init__(self, owner, source: ResolvedVideoSource, request, service):
        super().__init__(owner)
        from PySide6.QtMultimedia import QMediaPlayer, QVideoSink

        self.source = source
        self.owner = owner
        self.request = request
        self.service = service
        self.prepared: PreparedVideo | None = None
        self._pool = owner.pool
        self.cancelled = Event()
        self._verifying = False
        self.player = QMediaPlayer(self)
        self.sink = QVideoSink(self)
        self.player.setVideoSink(self.sink)
        options = self.player.playbackOptions()
        options.setProbeSize(source.open_policy.probe_bytes)
        self.player.setPlaybackOptions(options)
        self.started = time.perf_counter()
        self.loaded = None
        self.player.mediaStatusChanged.connect(self._status)
        self.player.setSource(QUrl.fromLocalFile(str(source.media_path)))

    def _status(self, status):
        if status == self.player.MediaStatus.LoadedMedia:
            self.loaded = time.perf_counter()
        elif status == self.player.MediaStatus.InvalidMedia and not self.cancelled.is_set():
            # The consumer may arrive after the error signal has already passed.
            remember_probe_failure(probe_key(self.source.media_path, self.source.revision))

    def verify(self) -> None:
        if self._verifying:
            return
        self._verifying = True

        def check():
            try:
                self.service.verify_source(self.request, self.prepared, cancelled=self.cancelled.is_set)
                ok = True
            except Exception:
                ok = False
            if not self.cancelled.is_set():
                try:
                    self.verified.emit(ok)
                except RuntimeError:
                    pass  # The receiving area has already been retired.

        self._pool.start(check, 1)


class WindowsVideoPreload(QObject):
    """One slot shared by hover, press, and the next matching Detail click."""

    resolved = Signal(object, object)

    def __init__(self, parent, *, session, epoch, writing):
        super().__init__(parent)
        self._session = session
        self._epoch = epoch
        self._writing = writing
        self.pool = QThreadPool(self)
        self.pool.setMaxThreadCount(1)
        self._dwell = QTimer(self)
        self._dwell.setSingleShot(True)
        self._dwell.timeout.connect(self._hover)
        self._expiry = QTimer(self)
        self._expiry.setSingleShot(True)
        self._expiry.timeout.connect(self.cancel)
        self._index = QPersistentModelIndex()
        self._request: VideoPreparationRequest | None = None
        self._service = None
        self._job = None
        self._model_connections = ()
        self._video: PreloadedVideo | None = None
        self._retiring: PreloadedVideo | None = None
        self._pressed = self._reserved = False
        self.resolved.connect(self._resolved)

    def bind(self, grid):
        self._grid = grid
        grid.viewport().installEventFilter(self)
        grid.entered.connect(self._entered)
        grid.viewportEntered.connect(self.cancel_hover)
        grid.previewClickPending.connect(self._reserve)
        grid.previewPreparationCancelled.connect(self.cancel_gesture)
        grid.previewCancelled.connect(self.cancel_gesture)
        grid.modelAboutToChange.connect(self.cancel)

    def eventFilter(self, watched, event):
        if event.type() in (QEvent.Type.Leave, QEvent.Type.Wheel):
            self.cancel_hover()
        if event.type() == QEvent.Type.MouseMove and not event.buttons() and not self._pressed and not self._reserved:
            index = self._grid.indexAt(event.position().toPoint())
            if index != self._index:
                self._entered(index)
            elif self._dwell.isActive():
                self._dwell.start(200)
        return False

    def _entered(self, index):
        if self._pressed or self._reserved or index == self._index:
            return
        self.cancel()
        if self._retiring is None and self._grid.preview_enabled() and index.isValid():
            self._index = QPersistentModelIndex(index)
            self._dwell.start(200)
            emit_detail_event("video_preload_entered", generation=0)

    @staticmethod
    def _grid_request(index):
        source = map_to_root_source(index)
        describe = getattr(source.model(), "preview_descriptor", None)
        return describe(source.row()) if callable(describe) else None

    def _descriptor(self):
        return self._grid_request(QModelIndex(self._index))

    def _revalidate(self, *_):
        if not self._pressed and not self._reserved and self._descriptor() != self._request:
            self.cancel()

    def _hover(self):
        if not self._grid.isVisible() or not self._grid.preview_enabled():
            return
        request = self._descriptor()
        eligible = self._eligible(request)
        emit_detail_event("video_preload_dwell", generation=0, eligible=eligible)
        if eligible:
            self._start(request)
            model = self._index.model()
            if model is not None and self._request is not None:
                self._model_connections = (
                    model.dataChanged.connect(self._revalidate),
                    model.layoutChanged.connect(self._revalidate),
                    model.rowsRemoved.connect(self._revalidate),
                )
            self._expiry.start(2000)

    def _eligible(self, request):
        return bool(request and not request.is_live and fast_open_enabled(request.media_path, preview=True)
                    and not self._writing(request.media_path) and self._retiring is None)

    def press(self, request):
        self._dwell.stop()
        self._expiry.stop()
        if self._reserved or self._request != request or not self._current():
            self.cancel()
            if self._eligible(request):
                self._start(request)
        self._pressed = self._request is not None

    def _start(self, request):
        session = self._session()
        if session is None:
            return
        self._service = session.media_preparation
        self._library_epoch = self._epoch()
        self._request = request
        self._job = job = Event()
        service = self._service
        candidate = replace(request, try_fast_open=True, fast_open_exclusions=failed_sources())

        def resolve():
            try:
                source = service.resolve_fast_source(candidate, cancelled=job.is_set)
            except OSError:
                source = None
            except Exception:
                _LOG.debug("Speculative media probe unavailable", exc_info=True)
                source = None
            if not job.is_set():
                try:
                    self.resolved.emit(job, source)
                except RuntimeError:
                    pass

        self.pool.start(resolve)

    def _current(self):
        session = self._session()
        return (self._request is not None and session is not None and self._epoch() == self._library_epoch
                and session.media_preparation is self._service and not self._writing(self._request.media_path))

    @Slot(object, object)
    def _resolved(self, job, source):
        if job is not self._job:
            return
        if (source is None or not self._current()
                or (not self._pressed and not self._reserved and self._descriptor() != self._request)
                or probe_key(source.media_path, source.revision) in probe_failures):
            self.cancel()
            return
        try:
            self._video = PreloadedVideo(self, source, self._request, self._service)
        except (ImportError, RuntimeError):
            _LOG.debug("Qt speculative load unavailable", exc_info=True)
            self.cancel()
            return
        emit_detail_event("video_preload_started", generation=0, hover=not self._pressed and not self._reserved)

    def waiting_for_gesture(self, source: PreparedVideo | ResolvedVideoSource) -> bool:
        return bool(self._pressed and self._request and source.open_policy is not None
                    and source.asset_id == self._request.asset_id)

    def _reserve(self, index):
        if self._pressed and self._current() and self._grid_request(index) == self._request:
            self._reserved = True
            self._pressed = False
            self._expiry.start(2000)

    def take(self, prepared: PreparedVideo, *, detail: bool) -> PreloadedVideo | None:
        if detail != self._reserved or not (self._pressed or self._reserved):
            return None
        video = self._video
        if video is None or not self._current():
            self.cancel()
            return None
        source = video.source
        if (source.asset_id != prepared.asset_id or source.adjustment_path != prepared.adjustment_path
                or source.media_path != prepared.media_path or source.revision != prepared.source_revision
                or source.open_policy != prepared.open_policy
                or probe_key(source.media_path, source.revision) in probe_failures
                or video.player.mediaStatus() not in (video.player.MediaStatus.LoadingMedia,
                                                      video.player.MediaStatus.LoadedMedia)):
            self.cancel()
            return None
        self._video = None
        video.prepared = prepared
        video.player.mediaStatusChanged.disconnect(video._status)
        self.cancel()
        return video

    def cancel_hover(self):
        if not self._pressed and not self._reserved:
            self.cancel()

    def cancel_gesture(self, *_):
        if not self._reserved:
            self.cancel()

    def cancel(self, *_):
        self._dwell.stop()
        self._expiry.stop()
        for connection in self._model_connections:
            QObject.disconnect(connection)
        self._model_connections = ()
        self._index = QPersistentModelIndex()
        self._request = None
        self._service = None
        self._pressed = self._reserved = False
        if self._job is not None:
            self._job.set()
            self._job = None
        if self._video is None:
            return
        video, self._video = self._video, None
        self.retire(video)

    def retire(self, video):
        """Also accept back a loading player cancelled immediately after adoption."""
        self._retiring = video
        video.cancelled.set()
        video.setParent(self)
        player = video.player
        if player.mediaStatus() == player.MediaStatus.LoadingMedia:
            # Clearing the URL during FFmpeg probing can synchronously join its loader.
            player.mediaStatusChanged.connect(self._drain)
        else:
            self._release()

    def _drain(self, status):
        video = self._retiring
        if (video is not None and self.sender() is video.player
                and status != video.player.MediaStatus.LoadingMedia):
            QTimer.singleShot(0, self, lambda: self._release() if self._retiring is video else None)

    def _release(self):
        video, self._retiring = self._retiring, None
        if video is not None:
            video.player.setSource(QUrl())
            video.deleteLater()

    def flush(self):
        """Mutations and shutdown require a closed file handle before proceeding."""
        self.cancel()
        self._release()
        self.pool.waitForDone()

    @property
    def busy(self):
        return self._retiring is not None or self._video is not None or self._job is not None
