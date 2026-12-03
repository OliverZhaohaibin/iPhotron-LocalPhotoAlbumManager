"""Translate current recognition state without exposing runtime diagnostics."""

from iPhoto.domain.recognition_status import RecognitionScanStatus, RecognitionScanStatusCode
from iPhoto.gui.i18n import tr


def scan_status_text(
    kind: str,
    message: RecognitionScanStatus | str | None,
    *,
    pending: int = 0,
    models_installing: bool = False,
) -> str | None:
    label = tr("PeopleDashboard", "People") if kind == "face" else tr("PeopleDashboard", "Pets")
    if not message:
        if pending <= 0:
            return None
        code = RecognitionScanStatusCode.QUEUED
    elif isinstance(message, RecognitionScanStatus):
        code = message.code
    else:
        # Older integrations may send diagnostics as strings. Keep those in
        # tooltips; they are not translation keys or reliable state indicators.
        return tr(
            "PeopleDashboard",
            "{kind}: point to this message for recognition details.",
        ).format(kind=label)
    match code:
        case RecognitionScanStatusCode.QUEUED:
            text = tr("PeopleDashboard", "{kind}: waiting to start recognition.")
        case RecognitionScanStatusCode.PREPARING:
            text = tr("PeopleDashboard", "{kind}: preparing recognition…")
        case RecognitionScanStatusCode.WAITING:
            text = tr("PeopleDashboard", "{kind}: waiting for photos to be indexed…")
        case RecognitionScanStatusCode.RECOVERING:
            text = tr("PeopleDashboard", "{kind}: preparing saved recognition data…")
        case RecognitionScanStatusCode.SCANNING:
            text = tr("PeopleDashboard", "{kind}: recognizing photos in the background…")
        case RecognitionScanStatusCode.COMPLETED:
            return None
        case RecognitionScanStatusCode.DISABLED:
            text = tr("PeopleDashboard", "{kind}: recognition is turned off.")
        case RecognitionScanStatusCode.UNAVAILABLE:
            text = tr(
                "PeopleDashboard",
                "{kind}: recognition is not available for this library. Try reopening the library.",
            )
        case RecognitionScanStatusCode.MODELS_REQUIRED:
            if models_installing:
                return None
            text = tr(
                "PeopleDashboard",
                "{kind}: recognition models need attention. "
                "Open People & Pets Extension in Settings.",
            )
        case RecognitionScanStatusCode.INVALID_MODEL_OVERRIDE:
            text = tr(
                "PeopleDashboard",
                "{kind}: the configured model folder cannot be used. "
                "Check the model folder setting.",
            )
        case RecognitionScanStatusCode.RUNTIME_UNAVAILABLE:
            text = tr(
                "PeopleDashboard",
                "{kind}: recognition cannot run right now. "
                "Restart the app or check its installation.",
            )
        case RecognitionScanStatusCode.CONSOLIDATION_PAUSED:
            text = tr(
                "PeopleDashboard",
                "{kind}: organizing recognition results paused. Use Rescan to try again.",
            )
        case RecognitionScanStatusCode.PAUSED:
            text = tr(
                "PeopleDashboard", "{kind}: recognition paused. Try Rescan or reopen the library."
            )
        case RecognitionScanStatusCode.ASSET_RETRY:
            text = tr(
                "PeopleDashboard",
                "{kind}: some photos are waiting for another recognition attempt.",
            )
        case RecognitionScanStatusCode.ASSET_FAILED:
            text = tr(
                "PeopleDashboard",
                "{kind}: some photos could not be processed. Use Rescan to try again.",
            )
        case _:
            return None
    return text.format(kind=label)


def scan_status_details(
    message: RecognitionScanStatus | str | None,
    *,
    models_installing: bool = False,
) -> str:
    if isinstance(message, RecognitionScanStatus):
        if models_installing and message.code == RecognitionScanStatusCode.MODELS_REQUIRED:
            return ""
        return message.reason
    return message or ""
