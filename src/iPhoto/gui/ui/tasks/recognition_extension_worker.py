"""Qt transport for verified recognition extension installation."""

from concurrent.futures import CancelledError
from threading import Event

from PySide6.QtCore import QObject, QRunnable, Signal

from iPhoto.application.ports.extension_install import ExtensionInstallError
from iPhoto.application.ports.recognition_extension import RecognitionExtensionRequest
from iPhoto.application.services.recognition_extension_service import RecognitionExtensionService
from iPhoto.utils.logging import get_logger

_LOG = get_logger()


class _RecognitionUpgradeCheckSignals(QObject):
    finished = Signal(object, bool)


class RecognitionUpgradeCheckWorker(QRunnable):
    """Inspect existing model installations without blocking the GUI thread."""

    def __init__(self, service: RecognitionExtensionService) -> None:
        super().__init__()
        self.signals = _RecognitionUpgradeCheckSignals()
        self._service = service
        self._cancelled = Event()

    def cancel(self) -> None:
        self._cancelled.set()

    def run(self) -> None:
        if self._cancelled.is_set():
            return
        try:
            available = self._service.people_only_upgrade_available()
        except Exception:  # noqa: BLE001 - never propagate a background probe failure into Qt
            _LOG.exception("Could not check the People & Pets model upgrade")
            available = False
        if not self._cancelled.is_set():
            self.signals.finished.emit(self, available)


class RecognitionExtensionSignals(QObject):
    progress = Signal(int, int, str)
    finished = Signal(object)


class RecognitionExtensionWorker(QRunnable):
    def __init__(
        self, request: RecognitionExtensionRequest, service: RecognitionExtensionService
    ) -> None:
        super().__init__()
        self.signals = RecognitionExtensionSignals()
        self._request = request
        self._service = service
        self._cancelled = Event()

    def cancel(self) -> None:
        self._cancelled.set()

    def _report_progress(self, current: int, total: int, message: str) -> None:
        if not self._cancelled.is_set():
            self.signals.progress.emit(current, total, message)

    def run(self) -> None:
        if self._cancelled.is_set():
            return
        try:
            result = self._service.execute(
                self._request, self._report_progress, is_cancelled=self._cancelled.is_set
            )
        except CancelledError:
            return
        except ExtensionInstallError as exc:
            result = exc
        except Exception:
            _LOG.exception("Recognition extension installation failed unexpectedly")
            result = ExtensionInstallError("installation", "install")
        if not self._cancelled.is_set():
            self.signals.finished.emit(result)
