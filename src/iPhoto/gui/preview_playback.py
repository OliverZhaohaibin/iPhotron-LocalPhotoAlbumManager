"""Thread-affine Qt playback for the Windows raw NV12 preview."""

from __future__ import annotations

import logging
import time
from pathlib import Path
from threading import Lock

from PySide6.QtCore import QObject, QThread, Qt, QUrl, Signal, Slot
from PySide6.QtMultimedia import QMediaPlayer, QVideoFrame, QVideoSink

from .detail_profile import detail_profile_enabled
from .preview_diagnostics import profile_video_frame
from .preview_frame import PreviewNv12Frame
from .preview_preparation import preview_event

_log = logging.getLogger(__name__)


class _LatestFrame[T]:
    """One replaceable frame with at most one outstanding wake-up."""

    def __init__(self) -> None:
        self._lock = Lock()
        self._serial: int | None = None
        self._frame: T | None = None
        self._scheduled = False

    def reset(self, serial: int | None) -> None:
        with self._lock:
            self._serial, self._frame = serial, None

    def invalidate(self) -> None:
        with self._lock:
            self._serial = None

    def accepts(self, serial: int) -> bool:
        with self._lock:
            return self._serial == serial

    def offer(self, serial: int, frame: T, *, replace: bool = True) -> bool:
        with self._lock:
            if self._serial != serial or (not replace and self._frame is not None):
                return False
            self._frame = frame
            if self._scheduled:
                return False
            self._scheduled = True
            return True

    def take(self) -> tuple[int | None, T | None]:
        with self._lock:
            self._scheduled = False
            frame, self._frame = self._frame, None
            return self._serial, frame


class _Decoder(QObject):
    frame_ready = Signal()
    failed = Signal(int, str)
    retired = Signal(int)
    _frame_waiting = Signal()

    def __init__(self, incoming: _LatestFrame[QVideoFrame], outgoing: _LatestFrame[PreviewNv12Frame]):
        super().__init__()
        self._incoming, self._outgoing = incoming, outgoing
        self._serial: int | None = None
        self._generation = 0
        self._profile_scope = "long_press_preview"
        self._profile_request_generation = 0
        self._decoded_serial = 0
        self._started = self._primed = self._playing = self._failed = False
        self._player: QMediaPlayer | None = None
        self._sink: QVideoSink | None = None
        self._frame_waiting.connect(self._copy_latest, Qt.ConnectionType.QueuedConnection)

    @Slot(int, int, str, int)
    def load(self, serial: int, generation: int, path: str, probe_bytes: int) -> None:
        if not self._incoming.accepts(serial):
            return
        self._serial, self._generation = serial, generation
        self._profile_request_generation = generation
        self._decoded_serial = 0
        self._started = self._primed = self._playing = self._failed = False
        try:
            started = time.perf_counter()
            self._player = player = QMediaPlayer(self)
            self._sink = sink = QVideoSink(self)
            preview_event("threaded_runtime_create_end", generation, duration_ms=(time.perf_counter() - started) * 1000)
            sink.videoFrameChanged.connect(
                lambda frame: self._accept_frame(serial, frame), Qt.ConnectionType.DirectConnection,
            )
            player.setVideoSink(sink)
            player.mediaStatusChanged.connect(self._status_changed)
            player.errorOccurred.connect(self._media_error)
            if probe_bytes:
                options = player.playbackOptions()
                options.setProbeSize(probe_bytes)
                player.setPlaybackOptions(options)
            player.setSource(QUrl.fromLocalFile(path))
            preview_event("video_source_set", generation, probe_bytes=probe_bytes, threaded=True)
        except Exception:  # noqa: BLE001 - optional Qt playback path
            _log.exception("Could not start threaded long-press preview")
            self._report_failure("decoder_setup")

    @Slot(QMediaPlayer.MediaStatus)
    def _status_changed(self, status) -> None:
        if self.sender() is not self._player or self._serial is None or not self._incoming.accepts(self._serial):
            return
        if status == QMediaPlayer.MediaStatus.LoadedMedia and not self._started:
            self._started = True
            preview_event("media_loaded", self._generation, threaded=True)
            if not self._player.hasVideo():
                self._report_failure("no_video_track")
                return
            self._player.setActiveAudioTrack(-1)
            self._player.play()

    @Slot(QMediaPlayer.Error, str)
    def _media_error(self, _error, _message: str) -> None:
        if self.sender() is self._player:
            self._report_failure("media_error")

    def _accept_frame(self, serial: int, frame: QVideoFrame) -> None:
        # Qt can deliver from its decoder thread. Only the bounded mailbox
        # and a queued wake-up cross to the worker in this callback.
        playing = self._playing
        if serial != self._serial or (self._primed and not playing) or not frame.isValid():
            return
        if self._incoming.offer(serial, QVideoFrame(frame), replace=playing):
            self._frame_waiting.emit()

    @Slot()
    def _copy_latest(self) -> None:
        serial, frame = self._incoming.take()
        if (
            serial is None or serial != self._serial or frame is None
            or self._failed or (self._primed and not self._playing)
        ):
            return
        first = not self._primed
        if first:
            self._primed = True
            self._player.pause()
            preview_event("first_valid_frame_decoded", self._generation, pts_us=frame.startTime())
        started = time.perf_counter()
        try:
            self._decoded_serial += 1
            profile = None
            if detail_profile_enabled() and (first or self._decoded_serial % 8 == 0):
                profile = self
                profile_video_frame(self, frame, serial, self._decoded_serial)
            copied = PreviewNv12Frame.copy_from(frame, profile=profile)
        except (RuntimeError, ValueError, TypeError):
            copied = None
        if copied is None:
            self._report_failure("frame_mapping")
            return
        if first:
            preview_event(
                "first_frame_copy", self._generation,
                duration_ms=(time.perf_counter() - started) * 1000.0,
                staged_bytes=sum(plane.size() for plane in copied.planes),
            )
        if self._outgoing.offer(serial, copied, replace=not first):
            self.frame_ready.emit()

    def _report_failure(self, reason: str) -> None:
        if self._serial is None or self._failed:
            return
        self._failed = True
        self.failed.emit(self._serial, reason)

    @Slot(int)
    def resume(self, serial: int) -> None:
        if self._serial == serial and self._incoming.accepts(serial) and not self._failed:
            self._playing = True
            self._player.play()
            preview_event("playback_resumed", self._generation, threaded=True)

    @Slot(int)
    def clear(self, serial: int) -> None:
        self._incoming.reset(None)
        if self._serial == serial:
            self._serial = None
            started = time.perf_counter()
            player, self._player = self._player, None
            sink, self._sink = self._sink, None
            if player is not None:
                player.setVideoSink(None)
                if sink is not None:
                    sink.setVideoFrame(QVideoFrame())
                player.setSource(QUrl())
                player.deleteLater()
            if sink is not None:
                sink.deleteLater()
            preview_event(
                "source_clear", self._generation, threaded=True,
                duration_ms=(time.perf_counter() - started) * 1000.0,
            )
        self.retired.emit(serial)

    @Slot()
    def shutdown(self) -> None:
        if self._serial is not None:
            self.clear(self._serial)
        QThread.currentThread().quit()


class WindowsPreviewPlayback(QObject):
    """Own one decoder and retire it before admitting the next source."""

    frame_ready = Signal(int, object)
    failed = Signal(int, str)
    idle = Signal()
    _load = Signal(int, int, str, int)
    _resume = Signal(int)
    _clear = Signal(int)
    _shutdown = Signal()

    def __init__(self, parent: QObject) -> None:
        super().__init__(parent)
        self._serial = 0
        self._generation: int | None = None
        self.source_generation: int | None = None
        self._closed = False
        self._incoming = _LatestFrame[QVideoFrame]()
        self._outgoing = _LatestFrame[PreviewNv12Frame]()
        self._thread = QThread(self)
        self._thread.setObjectName("WindowsPreviewPlayback")
        self._decoder = _Decoder(self._incoming, self._outgoing)
        self._decoder.moveToThread(self._thread)
        self._thread.finished.connect(self._decoder.deleteLater)
        self._load.connect(self._decoder.load)
        self._resume.connect(self._decoder.resume)
        self._clear.connect(self._decoder.clear)
        self._shutdown.connect(self._decoder.shutdown)
        self._decoder.frame_ready.connect(self._take_frame)
        self._decoder.failed.connect(self._on_failure)
        self._decoder.retired.connect(self._on_retired)
        parent.destroyed.connect(self.shutdown)
        self._thread.start()

    @property
    def busy(self) -> bool:
        return self.source_generation is not None

    def start(self, generation: int, path: Path, probe_bytes: int) -> None:
        if self._closed or self.busy:
            raise RuntimeError("The previous Windows preview source is still being retired")
        self._serial += 1
        self._generation = generation
        self.source_generation = generation
        self._incoming.reset(self._serial)
        self._outgoing.reset(self._serial)
        self._load.emit(self._serial, generation, str(path), probe_bytes)

    def resume(self, generation: int) -> None:
        if generation == self._generation:
            self._resume.emit(self._serial)

    def stop(self) -> None:
        if self._generation is None:
            return
        self._generation = None
        self._incoming.invalidate()
        self._outgoing.reset(None)
        self._clear.emit(self._serial)

    @Slot()
    def shutdown(self) -> None:
        if not self._closed:
            self._closed = True
            self.stop()
            self._shutdown.emit()
            self._thread.wait()

    @Slot()
    def _take_frame(self) -> None:
        serial, frame = self._outgoing.take()
        if serial == self._serial and self._generation is not None and frame is not None:
            self.frame_ready.emit(self._generation, frame)

    @Slot(int, str)
    def _on_failure(self, serial: int, reason: str) -> None:
        if serial == self._serial and self._generation is not None:
            self.failed.emit(self._generation, reason)

    @Slot(int)
    def _on_retired(self, serial: int) -> None:
        if serial == self._serial:
            self.source_generation = None
            if not self._closed:
                self.idle.emit()
