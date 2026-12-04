"""Qt transport for session-owned, filesystem-aware identity queries."""

from PySide6.QtCore import QObject, QRunnable, Signal


class IdentityAvailabilitySignals(QObject):
    finished = Signal(int, object, object)


class IdentityAvailabilityWorker(QRunnable):
    def __init__(self, serial, context, signals):
        super().__init__()
        self._serial = serial
        self._context = context
        self._signals = signals

    def run(self) -> None:
        item, queries, _phase = self._context
        try:
            result = queries.validate_identity_availability(f"{item.kind}:{item.item_id}")
        except Exception:
            result = None
        try:
            self._signals.finished.emit(self._serial, self._context, result)
        except RuntimeError:
            # The hosting window may have been destroyed while storage was read.
            return
